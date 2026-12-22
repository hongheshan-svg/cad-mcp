"""Trial re-sizing of matching rectangular, two-hole gripper pads."""
from copy import copy
from typing import Literal

from pydantic import Field, model_validator

from . import materials
from .drawing_delivery import Label
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .learn.step_pair import _common, _mounted, _volume
from .learn.tripod import Distance, _matrix
from .row_payload import _mass
from .rules import check_part, summarize
from .slot_layout import Allowance, Length


class GripPadSeries(Strict):
    basis: Label = Field(description="确认整组试件材料、表面、载荷边界、连接孔及候选规格的共同试验条件")
    candidate: Label
    direction: Literal["X", "Y"]
    part_no: Label
    material: Label
    surface_treatment: Label
    original_length_mm: Distance
    lengths_mm: list[Distance] = Field(min_length=1, max_length=12)
    width_mm: Distance
    thickness_mm: Distance
    pitch_mm: Distance
    bore_mm: Distance
    pair_mass_budget_kg: Length = Field(description="已计入附加随动件的两件指垫质量上界")
    density_upper_kg_m3: Length
    volume_allowance_percent: Allowance

    @model_validator(mode="after")
    def series(self):
        if self.lengths_mm != sorted(set(self.lengths_mm)) or self.lengths_mm[0] <= self.original_length_mm:
            raise ValueError("expected distinct increasing pad extensions")
        if (self.pitch_mm <= self.bore_mm or self.pitch_mm+self.bore_mm >= self.original_length_mm
                or self.bore_mm >= self.width_mm):
            raise ValueError("expected two separate internal holes")
        if self.density_upper_kg_m3 < materials.model_density(self.material, None):
            raise ValueError("pad density upper bound below library density")
        return self


def _pad(spec, length):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    from .learn.step_pair import _require_solid

    pad = BRepPrimAPI_MakeBox(gp_Pnt(-length/2, -spec.width_mm/2, 0), length, spec.width_mm, spec.thickness_mm).Solid()
    for sign in (-1, 1):
        axis = gp_Ax2(gp_Pnt(sign*spec.pitch_mm/2, 0, -1), gp_Dir(0, 0, 1))
        tool = BRepPrimAPI_MakeCylinder(axis, spec.bore_mm/2, spec.thickness_mm+2).Shape()
        cut = BRepAlgoAPI_Cut(pad, tool)
        if not cut.IsDone():
            raise ValueError("failed pad bore")
        it = TopExp_Explorer(cut.Shape(), TopAbs_SOLID)
        if not it.More():
            raise ValueError("empty pad")
        pad = _require_solid(it.Current())
        it.Next()
        if it.More():
            raise ValueError("split pad")
    return pad


def _job(request, spec, length):
    part = PartSpec(name="GripPad", title="平行夹持加长试验指垫", part_no=spec.part_no,
                    material=spec.material, surface_treatment=spec.surface_treatment,
                    parameters=dict(Length=length, Width=spec.width_mm, Thick=spec.thickness_mm,
                                    Pitch=spec.pitch_mm, Bore=spec.bore_mm),
                    base=dict(type="extrude", thickness="Thick", profile=dict(shape="rect", width="Length", height="Width")),
                    features=[dict(feature="hole", name="Passages", face="top", type="simple", size="Bore",
                                   depth="through", positions=[["-Pitch/2", 0], ["Pitch/2", 0]])])
    # Keep thin pad projections legible inside the same 160 mm A3 view budget.
    span = max(length, spec.width_mm, 3*spec.thickness_mm)
    scale = 5 if span <= 32 else 2 if span <= 80 else "auto"
    sheet = DrawingSpec(model=part.name, name="GripPad_Holes", sheet="A3", hole_table=True, scale=scale,
                        title_block=dict(Project=request.project, revision=request.revision, designer="AI",
                                         Quantity="2", QuantityLayout="GBAboveDescription"),
                        notes=["试验指垫，两件相对安装。", "夹持保持与连接待核，禁止投产。"]).for_ai()
    return dict(part=part.model_dump(mode="json"), drawing=sheet.planning_payload()), summarize(check_part(resolve_part(part)))


def screen_extensions(request, report, geometry, bodies, plate, timing, spec):
    """Original geometry must match before the same hole locations can be re-used."""
    board = request.board
    drive = board.drive
    jaws = drive.transfer.jaws
    poses = [_matrix(j.transform) for j in (jaws.negative, jaws.positive)]
    original = _pad(spec, spec.original_length_mm)
    for actual, pose in zip(geometry.jaws, poses, strict=True):
        nominal = _mounted(original, pose)
        difference = _volume(actual)+_volume(nominal)-2*_common(actual, nominal)
        if abs(difference) > max(1e-6, _volume(nominal)*1e-8):
            raise ValueError("pad template differs from installed STEP")
    result = dict(status="hold", trials=[], applied=False, requires_replan=True, production_release=False)
    route_issues = [set(t["issues"])-set(timing["transfer"]["issues"]) for t in timing["alternatives"]]
    other = min(route_issues, key=len)
    for length in spec.lengths_mm:
        mass = 2*float(_mass(length*spec.width_mm*spec.thickness_mm, spec.density_upper_kg_m3,
                             spec.volume_allowance_percent))
        trial = dict(length_mm=length, pair_stock_upper_kg=mass, issues=sorted(other))
        result["trials"].append(trial)
        if mass > spec.pair_mass_budget_kg:
            trial["issues"].append("pad_mass")
            continue
        job, trial["checks"] = _job(request, spec, length)
        if not trial["checks"]["passed"] or trial["checks"]["warnings"]:
            trial["issues"].append("pad_rules")
            continue
        branch = copy(geometry)
        branch.cache = {}
        pad = _pad(spec, length)
        branch.jaws = [_mounted(pad, pose) for pose in poses]
        path = branch.evaluate(board, report, bodies, plate, spec.candidate, spec.direction,
                               timing["center_span_mm"], drive.moments.product_datum_mm,
                               count=len(timing["alternatives"][0]["stations"]))
        geometry.queries = branch.queries
        trial["transfer"] = path
        trial["issues"].extend(path["issues"])
        if not trial["issues"] and "job" not in result:
            result.update(job=job, selected_length_mm=length, status="trial_only")
    return result
