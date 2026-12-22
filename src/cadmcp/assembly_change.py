"""Registration and intended changes for two flattened STEP assembly exports."""
import math
from typing import Annotated

from pydantic import AfterValidator, Field, model_validator

from .assembly_step import Row, Vector
from .drawing_delivery import Label
from .ir.common import Strict
from .ring_plate import RingFile
from .step_change import MaterialEdit, SpanResize


def _rigid(matrix):
    axes = [row[:3] for row in matrix]
    if any(abs(math.fsum(x*y for x, y in zip(a, b))-int(i == j)) > 1e-9
           for i, a in enumerate(axes) for j, b in enumerate(axes)):
        raise ValueError("expected an orthogonal pose, translation in mm")
    return matrix


Frame = Annotated[tuple[Row, Row, Row], AfterValidator(_rigid)]


class RegisteredMember(Strict):
    path: Label = Field(description="带实例编号的完整层级路径，两版用同一编号体系")
    body: Label = Field(description="同一实例内稳定的实体标识，不用 STEP 顺序号")
    configuration: Label
    source: Label = Field(description="可区别同名件的来源标识，例如受控文件路径或文档标识")
    pose: Frame = Field(description="该实例从零件局部到公共装配坐标的 3×4 正交变换，平移 mm")
    bounds_mm: tuple[Vector, Vector]


class RegisteredScene(Strict):
    scene: RingFile
    members: dict[Label, RegisteredMember] = Field(min_length=1, max_length=48)

    @model_validator(mode="after")
    def registration(self):
        instances, identities = {}, set()
        for m in self.members.values():
            if any(a >= b for a, b in zip(*m.bounds_mm)):
                raise ValueError("invalid member bounds")
            key = m.path.casefold(), m.body.casefold()
            if key in identities:
                raise ValueError("duplicate occurrence and body")
            identities.add(key)
            facts = m.path, m.configuration, m.source, m.pose
            if instances.setdefault(key[0], facts) != facts:
                raise ValueError("all bodies of an occurrence must share configuration, source and pose")
        return self


class MemberTarget(Strict):
    pose: Frame | None = Field(default=None, description="预期新版实例位姿，省略时须保持原位")
    resizes: list[SpanResize] = Field(default_factory=list, max_length=8)
    edits: list[MaterialEdit] = Field(default_factory=list, max_length=24)


class AssemblyChange(Strict):
    basis: Label
    before: RegisteredScene
    after: RegisteredScene
    targets: dict[Label, MemberTarget] = Field(default_factory=dict,
        description="用旧版登记键声明局部改动。任一实体指定位姿时适用于同一实例全部实体")
    include_unchanged: bool = False
    diagnose_bores: bool = Field(default=False,
        description="对未解释的去料试算内部平移和完整直圆孔，回放核对并筛查配套圆柱。诊断不豁免异常")

    @model_validator(mode="after")
    def coverage(self):
        poses = {}
        for label, target in self.targets.items():
            if label not in self.before.members:
                raise ValueError("target must reference an original member")
            path = self.before.members[label].path
            if target.pose and poses.setdefault(path, target.pose) != target.pose:
                raise ValueError("conflicting pose targets on one occurrence")
            steps = [*target.resizes, *target.edits]
            if len({s.name.casefold() for s in steps}) != len(steps):
                raise ValueError("duplicate edit name for member")
        return self
