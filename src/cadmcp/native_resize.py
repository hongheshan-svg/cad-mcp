"""Bind a whole-span driver to an independently replayable shape change."""
import math
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .ring_plate import Digest, RingFile
from .slot_layout import Position
from .step_change import MaterialEdit, SpanResize, StepChange


class SpanDrive(Strict):
    axis: Literal["X", "Y", "Z"]
    name: Label = Field(description="原生零件中直接控制该轴外包总长的完整尺寸名，单位 mm")


class SpanSample(Strict):
    native_sha256: Digest
    configuration: Label
    step: RingFile
    dimensions_mm: dict[Label, Position] = Field(min_length=1, max_length=512,
        description="从对应构型独立抄录的全名及毫米值，仅作候选筛查")


class SpanVariant(SpanSample):
    resizes: list[SpanResize] = Field(min_length=1, max_length=8)


class SpanFamily(Strict):
    basis: Label
    axis: Literal["X", "Y", "Z"]
    original: SpanSample
    variants: list[SpanVariant] = Field(min_length=2, max_length=8)

    @model_validator(mode="after")
    def distinct(self):
        members = [self.original, *self.variants]
        if (len({m.native_sha256 for m in members}) != len(members)
                or len({m.step.sha256 for m in members}) != len(members)):
            raise ValueError("duplicate family sample")
        for member in members:
            if len({k.casefold() for k in member.dimensions_mm}) != len(member.dimensions_mm):
                raise ValueError("conflicting dimension names")
        for variant in self.variants:
            if any(op.axis != self.axis for op in variant.resizes):
                raise ValueError("vary only the selected axis in this study")
            StepChange(basis=self.basis, original=self.original.step, resizes=variant.resizes, edits=[])
        return self


def screen_drives(request, lengths):
    rows = []
    candidates = None
    for member, length in zip([request.original, *request.variants], lengths, strict=True):
        matches = {name for name, value in member.dimensions_mm.items()
                   if math.isclose(value, length, rel_tol=0, abs_tol=1e-5)}
        candidates = matches if candidates is None else candidates & matches
        rows.append(dict(native_sha256=member.native_sha256, step_sha256=member.step.sha256,
                         configuration=member.configuration, span_mm=length, candidates=sorted(matches)))
    separated = []
    for length in sorted(lengths):
        if not separated or length-separated[-1] >= .001-1e-6:
            separated.append(length)
    issues = []
    if len(separated) < 3:
        issues.append("insufficient_distinct_spans")
    if len(candidates) != 1:
        issues.append("ambiguous_driver" if candidates else "no_common_driver")
    return dict(axis=request.axis, basis=request.basis, samples=rows, issues=issues,
                candidates=sorted(candidates), distinct_spans=len(separated),
                suggested_drive=None if issues else dict(axis=request.axis, name=next(iter(candidates))),
                native_controls_verified=False, production_release=False)


class FeatureDrive(Strict):
    name: Label = Field(description="独立控制局部特征的原生毫米尺寸全名")
    from_mm: Position
    to_mm: Position

    @model_validator(mode="after")
    def changes_value(self):
        if abs(self.to_mm-self.from_mm) < .001-1e-9:
            raise ValueError("feature dimension must change by at least 0.001 mm")
        return self


class NativeResize(Strict):
    change_id: Label
    source: RingFile = Field(description="工作区母件 SLDPRT 和 SHA-256")
    configuration: Label
    save_as: Label
    basis: Label
    original: RingFile = Field(description="同构型、同局部坐标下独立留存的母件 STEP 和 SHA-256")
    resizes: list[SpanResize] = Field(max_length=8)
    drives: list[SpanDrive] = Field(max_length=3)
    feature_drives: list[FeatureDrive] = Field(default_factory=list, max_length=12,
        description="总长调整后依次设置的局部尺寸，须同时提供去料对照")
    material_edits: list[MaterialEdit] = Field(default_factory=list, max_length=12,
        description="总长调整后的预期去料，用于独立复核。只向 SW 发送尺寸命令，不直接执行这些切削操作")
    panel_k_factor: float | None = Field(default=None, ge=0, le=1, strict=True,
        description="仅四边双折回边板提供。对母件及新件复开的成形 STEP 分别试展，不能替代原生展开")
    dry_run: bool = Field(default=True, strict=True)

    def change(self, *, baseline=False):
        return StepChange(basis=self.basis, original=self.original, edits=[] if baseline else self.material_edits,
                          resizes=[] if baseline else self.resizes)

    @model_validator(mode="after")
    def unique(self):
        axes = {drive.axis for drive in self.drives}
        if (axes != {op.axis for op in self.resizes} or len(axes) != len(self.drives)
                or len({d.name.casefold() for d in self.drives}) != len(axes)):
            raise ValueError("one distinct full-span driver is required per resized axis")
        all_drives = [*self.drives, *self.feature_drives]
        if not all_drives or len({d.name.casefold() for d in all_drives}) != len(all_drives):
            raise ValueError("expected distinct native dimensions")
        if (bool(self.feature_drives) != bool(self.material_edits)
                or any(op.operation != "remove" for op in self.material_edits)):
            raise ValueError("feature drivers require matching removal operations")
        self.change()
        return self


def drive_plan(request, old_box, new_box):
    rows = []
    for drive in request.drives:
        i = "XYZ".index(drive.axis)
        old, new = (box[1][i]-box[0][i] for box in (old_box, new_box))
        delta = sum(s.high_shift_mm-s.low_shift_mm for s in request.resizes if s.axis == drive.axis)
        if (not math.isclose(new-old, delta, rel_tol=0, abs_tol=1e-5)
                or abs(delta) < .000999 or min(old, new) <= 0):
            raise ValueError("expected a nonzero change of the complete span")
        rows.append(dict(axis=drive.axis, name=drive.name, from_mm=round(old, 6), to_mm=round(new, 6)))
    rows.extend(dict(axis=None, name=d.name, from_mm=d.from_mm, to_mm=d.to_mm)
                for d in request.feature_drives)
    return rows


def verify_controls(info, configuration, plan, *, revised):
    if info.get("kind") != "part" or info.get("configuration") != configuration:
        raise ValueError("unexpected native part or configuration")
    for drive in plan:
        name = drive["name"]
        hits = [d for d in info.get("dimensions", []) if d["name"].casefold() == name.casefold()]
        if (len(hits) != 1 or hits[0]["name"] != name or hits[0].get("unit") != "mm"
                or hits[0].get("driven") is not False
                or any(eq["lhs"].casefold() == name.casefold() for eq in info.get("equations", []))):
            raise ValueError(f"expected an unambiguous independent mm dimension: {name}")
        value = hits[0].get("value")
        if type(value) not in (int, float) or not math.isclose(
                value, drive["to_mm" if revised else "from_mm"], rel_tol=0, abs_tol=1e-5):
            expected = "the full span" if drive["axis"] else "the declared feature value"
            raise ValueError(f"dimension does not match {expected}: {name}")
