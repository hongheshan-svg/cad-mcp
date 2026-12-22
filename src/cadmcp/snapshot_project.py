"""A fixed trial drawn from independent component and assembly STEP evidence."""
from collections import Counter
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir import AssemblySpec, DrawingSpec
from .ir.assembly import NativeVersion
from .ir.assembly_resolve import euler_xyz, matmul, rotate_xyz, same_frame, translate
from .ir.common import Strict
from .jaw_pickup import Pose
from .ring_plate import RingFile
from .stepped_joint import _rigid_matrix

Name = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")]
Count = Annotated[int, Field(strict=True, ge=0, le=1000000)]


class SnapshotPart(Strict):
    step: RingFile
    part_no: Label
    title: Label
    material: Label
    basis: Label
    origin: Literal["native", "sample"] = Field(description="变更工作区原生自制件，或只供试装的独立外购样件 STEP")
    version: NativeVersion | None = None
    listed_quantity: Count | None = Field(None, description="同一套安装态清单的数量。未找到记录须留空")
    conflicts: list[Label] = Field(default_factory=list, max_length=16)

    @model_validator(mode="after")
    def valid(self):
        if self.origin == "sample" and self.version:
            raise ValueError("an imported sample cannot claim an existing native version")
        return self


class SnapshotMember(Strict):
    model: Name
    pose: Pose

    @model_validator(mode="after")
    def registered(self):
        _rigid_matrix(self.pose)
        return self


class SnapshotState(Strict):
    name: Name
    part_no: Label
    title: Label
    snapshot: RingFile
    members: dict[Name, SnapshotMember] = Field(min_length=1, max_length=64)
    thread_pairs: list[tuple[Name, Name]] = Field(default_factory=list, max_length=64,
        description="螺钉实例和受孔件实例，逐对验证名义杆与底孔重叠。禁止列入其他干涉")


class SnapshotProject(Strict):
    project: Label
    parts: dict[Name, SnapshotPart] = Field(min_length=1, max_length=64, description="键为工作区原生文件主名")
    states: list[SnapshotState] = Field(min_length=1, max_length=8, description="第一项为安装态，检修状态仅允许移动或移除")
    sheet: Literal["auto", "A4", "A3", "A2", "A1", "A0"] = "auto"

    @model_validator(mode="after")
    def coherent(self):
        first = self.states[0].members
        if {v.model for v in first.values()} != self.parts.keys():
            raise ValueError("installed snapshot must use every registered definition")
        names = [*self.parts, *(k for s in self.states for k in (s.name, s.name+"_DRW"))]
        identifiers = [p.part_no for p in self.parts.values()]+[s.part_no for s in self.states]
        for values in (names, identifiers, first):
            if len({n.strip().casefold() for n in values}) != len(values):
                raise ValueError("document, part and occurrence identifiers must each be distinct")
        reserved = {"CON", "NUL", "PRN", "AUX", *(f"{k}{i}" for k in ("COM", "LPT") for i in range(1, 10))}
        if any(n.upper() in reserved for n in names):
            raise ValueError("reserved filename")
        if sum(len(s.members) for s in self.states) > 128:
            raise ValueError("split the snapshot project")
        for state in self.states:
            if any(k not in first or first[k].model != m.model for k, m in state.members.items()):
                raise ValueError("state changed a registered occurrence or substituted its definition")
            if (len({a for a, _ in state.thread_pairs}) != len(state.thread_pairs)
                    or any(a == b or a not in state.members or b not in state.members for a, b in state.thread_pairs)):
                raise ValueError("unknown or repeated nominal thread pair")
        return self


def register(q):
    counts = Counter(m.model for m in q.states[0].members.values())
    bills = []
    for key, part in q.parts.items():
        n = counts[key]
        issues = list(part.conflicts)
        if part.listed_quantity is None:
            issues.append("no_listed_quantity")
        elif part.listed_quantity != n:
            issues.append("quantity_mismatch")
        if part.origin == "sample":
            issues.append("sample_only")
        bills.append(dict(model=key, part_no=part.part_no, title=part.title, material=part.material,
                          installed_quantity=n, listed_quantity=part.listed_quantity, basis=part.basis,
                          issues=issues, procurement_verified=False))
    return bills


def documents(q, state, versions):
    components, refs = [], {}
    for name, member in state.members.items():
        pose = member.pose
        rotation = euler_xyz(pose)
        offset = [v[3] for v in pose[:3]]
        if not same_frame(pose, matmul(translate(*offset), rotate_xyz(*rotation))):
            raise ValueError(f"cannot reproduce {name} by a rigid placement")
        key = member.model
        src = f"file:{key}.SLDPRT"
        refs[src] = q.parts[key].step
        components.append(dict(id=name, source=src, expected_native=versions.get(key),
                               place=dict(mode="fixed", rotate=rotation, offset=offset)))
    assembly = AssemblySpec(name=state.name, part_no=state.part_no, title=state.title, components=components,
                            properties=dict(Designer="AI", CADMCP_REVIEW="hold"))
    drawing = DrawingSpec(name=state.name+"_DRW", model=state.name, sheet=q.sheet, dimensions="none",
                          sections="none", views=[dict(type=v) for v in ("front", "top", "left")],
                          title_block=dict(designer="AI", revision="TRIAL", Project=q.project),
                          notes=["固定位置试装。仅供复核，禁止采购及投产。",
                                 "螺纹按名义实体表示，配合、承载及检修条件待核。",
                                 "本页明细按当前状态统计，不跨状态累加。"])
    return assembly, drawing, refs
