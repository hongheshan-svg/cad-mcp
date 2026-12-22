"""Compile a screened slot joint into a two-plate trial with a measured hex sample."""
from itertools import combinations
import math
from typing import Literal

from pydantic import Field

from .drawing_delivery import Label
from .ir import AssemblySpec, DrawingSpec, PartSpec
from .ir.assembly_resolve import SourceInfo, resolve_assembly
from .ir.common import Strict
from .ir.resolve import resolve_part
from .ring_plate import RingFile, _Loss, _Size
from .rules import check_part
from .slot_joint import SlotJoint, plan_slot_joint
from .standards import tapped_size


class BackRelief(Strict):
    side: Literal["+X", "-X", "+Y", "-Y"]
    limit_mm: float = Field(strict=True, ge=-10000, le=10000, description="有向坐标上限，如 -Y 侧用 -y")
    from_depth_mm: _Loss = Field(description="从攻丝面向下，最早可能触及退让区的深度")


class SlotFixture(Strict):
    name: Label
    basis: Label
    code: Label
    sample: RingFile
    thread: Label
    plate_material: Label
    block_material: Label
    plate_density_kg_m3: float | None = Field(None, strict=True, gt=0, le=100000)
    block_density_kg_m3: float | None = Field(None, strict=True, gt=0, le=100000)
    block_mm: tuple[_Size, _Size, _Size] = Field(description="以板零点为中心的矩形底座最小尺寸")
    alternatives_mm: list[tuple[_Size, _Size]] = Field(default_factory=list, max_length=16,
                                                     description="按试算顺序列出允许替换的上板坯料，原尺寸优先")
    drill_angle_deg: float = Field(strict=True, gt=0, lt=180)
    tip_extra_mm: _Loss
    radial_extra_mm: _Loss
    min_back_mm: _Size
    min_wall_mm: _Size
    thread_loss_mm: _Loss
    min_effective_mm: _Size
    reliefs: list[BackRelief] = Field(default_factory=list, max_length=12,
                                     description="另核背面退让禁止区，不在矩形试块上切除")


def _stock(req, fixture, screw, sample):
    nominal, drill, _ = tapped_size(fixture.thread)
    rod = req.layout.rods[0].diameter_max_mm
    length = screw.length
    if (sample["role"] != "bolt" or sample["sha256"] != fixture.sample.sha256.lower()
            or abs(sample["shank_mm"]-nominal) > 1e-5 or rod < nominal
            or abs(sample["length_mm"]-length.nominal_mm) > length.error_mm+1e-5
            or sample["envelope_mm"] > screw.head_max_mm+1e-5
            or sample["lands"][0]["inner_mm"] > screw.bearing_inner_max_mm+1e-5
            or sample["lands"][0]["outer_mm"] < screw.bearing_outer_min_mm-1e-5):
        raise ValueError("hex sample differs from requested screw or declared bounds")
    pilot, thread = req.pilot_depth, req.thread_depth
    tip = drill / (2*math.tan(math.radians(fixture.drill_angle_deg/2)))
    back = fixture.block_mm[2]-pilot.nominal_mm-pilot.error_mm-tip-fixture.tip_extra_mm
    error = req.layout.rod_location_mm
    centers = [r.at_mm for r in req.layout.rods]
    walls = []
    for i, (x, y) in enumerate(centers):
        for depth, radius, role in [
            (thread.nominal_mm+thread.error_mm, nominal/2, "thread"),
            (pilot.nominal_mm+pilot.error_mm+tip+fixture.tip_extra_mm, drill/2, "pilot")]:
            radial = radius+error+fixture.radial_extra_mm
            walls.append(dict(rod=i, feature=role, boundary="block", wall_mm=min(
                fixture.block_mm[0]/2-abs(x), fixture.block_mm[1]/2-abs(y))-radial))
            for j, r in enumerate(fixture.reliefs):
                if depth < r.from_depth_mm:
                    continue
                coord = {"+X": x, "-X": -x, "+Y": y, "-Y": -y}[r.side]
                walls.append(dict(rod=i, feature=role, boundary=f"relief{j}", wall_mm=r.limit_mm-coord-radial))
    for (i, a), (j, b) in combinations(enumerate(centers), 2):
        span = math.hypot(*(max(0., abs(u-v)-2*error) for u, v in zip(a, b)))
        walls.append(dict(rod=i, feature="thread", boundary=f"rod{j}",
                          wall_mm=span-nominal-2*fixture.radial_extra_mm))
    # Do not count a plate overhang as rigid backing for the head.
    backing = min(min(fixture.block_mm[0]/2-abs(x), fixture.block_mm[1]/2-abs(y))
                  for x, y in centers)-error-screw.head_max_mm/2
    holds = []
    if backing < req.clearance_mm-1e-8:
        holds.append("head_backing")
    if back < fixture.min_back_mm-1e-8:
        holds.append("back_wall")
    if min(r["wall_mm"] for r in walls) < fixture.min_wall_mm-1e-8:
        holds.append("side_wall")
    projection = length.nominal_mm-length.error_mm-req.grip.nominal_mm-req.grip.error_mm
    engagement = min(thread.nominal_mm-thread.error_mm, projection)-fixture.thread_loss_mm
    if engagement < fixture.min_effective_mm-1e-8:
        holds.append("effective_engagement")
    return dict(holds=holds, back_mm=back, backing_margin_mm=backing, point_depth_mm=tip, walls=walls,
                effective_min_mm=engagement, pilot_diameter_mm=drill)


def _parts(req, f, feature, size, screw, sample):
    def plate(key, title, dims, material, density, holes):
        return PartSpec(name=f.name+key, part_no=f.name+key, title=title, material=material,
                        material_density_kg_m3=density,
                        parameters=dict(Width=dims[0], Height=dims[1], Thickness=dims[2]),
                        base=dict(type="extrude", profile=dict(shape="rect", width="Width", height="Height"),
                                  thickness="Thickness"), features=[holes])

    def tol(dim):
        return dict(lower=-dim.error_mm, upper=dim.error_mm) if dim.error_mm else None

    tap = dict(feature="hole", name="Tap", type="tapped", size=f.thread, face="top",
               positions=[r.at_mm for r in req.layout.rods], depth=req.pilot_depth.nominal_mm,
               thread_depth=req.thread_depth.nominal_mm, drill_point_angle=f.drill_angle_deg,
               thread_depth_tolerance=tol(req.thread_depth), pilot_depth_tolerance=tol(req.pilot_depth))
    base = plate("-01", "盲孔试块", f.block_mm, f.block_material, f.block_density_kg_m3, tap)
    cover = plate("-02", "长槽试板", (*size, req.grip.nominal_mm), f.plate_material, f.plate_density_kg_m3, feature)
    gauge = PartSpec(name=f.name+"-03", part_no=f.name+"-03", title="头部回转包络试规",
                     material=f.block_material, material_density_kg_m3=f.block_density_kg_m3,
                     base=dict(type="shaft", steps=[
                         dict(length=screw.length.nominal_mm, diameter=req.layout.rods[0].diameter_max_mm),
                         dict(length=round(sample["height_mm"], 6), diameter=screw.head_max_mm)]))
    return base, cover, gauge

def _steps(req, f, parts, screw):
    def place(name, part, x, y, z):
        return dict(id=name, source="part:"+part.name, place=dict(mode="fixed", offset=[x, y, z]))

    base, cover, gauge = parts
    top = f.block_mm[2]
    depth = top+req.grip.nominal_mm-screw.length.nominal_mm
    items = [place("Base", base, 0, 0, 0), place("Plate", cover, 0, 0, top)]
    items += [place(f"Gauge{i}", gauge, *r.at_mm, depth) for i, r in enumerate(req.layout.rods, 1)]
    assembly = AssemblySpec(name=f.name, part_no=f.name, title="槽板零位包络试验", components=items)
    steps, sources, findings = [], {}, []
    for spec in parts:
        p = resolve_part(spec)
        findings.extend(dict(item=p.name, **row) for row in check_part(p))
        key = "part:"+p.name
        sources[key] = SourceInfo(key, "part", p.part_no, p.title, p.material, p.mass_kg, p.bbox, p.references)
        steps.append(dict(spec=spec.model_dump(mode="json", exclude_none=True), expect=dict(
            bbox_mm=list(p.bbox.size), bbox_tol_mm=.001, volume_mm3=p.volume_mm3, volume_tol_mm3=.01)))
    if any(r["severity"] == "error" for r in findings):
        return [], findings
    assy = resolve_assembly(assembly, sources.__getitem__)
    steps.append(dict(spec=assembly.model_dump(mode="json", exclude_none=True), expect=dict(
        bbox_mm=list(assy.bbox.size), bbox_tol_mm=.001)))
    for item in (*parts, assembly):
        notes = ["几何试验，禁止投产。"]
        if item is cover:
            notes.append(f"槽宽和端圆心距偏差分别为 ±{req.layout.width_error_mm:g} 和 ±{req.layout.pitch_error_mm:g} mm。")
        if item is gauge or item is assembly:
            notes.append("试规为圆柱回转包络。底孔交叠未建牙型，不是采购件。")
        if item is base:
            notes.append("底孔深度按圆柱直段计，背面退让区仅另行校核。")
        drawing = DrawingSpec(model=item.name, sheet="A3", notes=notes,
                              title_block=dict(designer="AI", revision="TRIAL"))
        steps.append(dict(spec=drawing.model_dump(mode="json", exclude_none=True), expect=dict(pdf_pages=1)))
    return steps, findings


def plan_fixture(req: SlotJoint, f: SlotFixture, sample):
    """Preserve the hole pattern, never enlarge a blank outside the provided alternatives."""
    if (req.layout.moving != "plate" or req.zones or req.relocation or len(req.layout.tools) != 1
            or len(req.layout.rods) > 16):
        raise ValueError("use one cutter, one translating plate, at most 16 rods and no other fixtures")
    screw = next((s for s in req.hardware if s.code == f.code), None)
    if not screw:
        raise ValueError("fixture code must identify a supplied screw")
    stock = _stock(req, f, screw, sample)
    trials, steps, findings = [], [], []
    chosen = None
    for size in [req.layout.plate_mm, *f.alternatives_mm]:
        layout = req.layout.model_copy(update=dict(plate_mm=size))
        study = plan_slot_joint(req.model_copy(update=dict(layout=layout, hardware=[screw])))
        variant = study["layouts"][0]
        option = study["combinations"][0] if study["combinations"] else None
        reasons = list(stock["holds"])
        reasons.extend(option["failures"] if option else [variant["reason"]])
        trial = dict(plate_mm=list(size), layout=variant, option=option, holds=reasons)
        trials.append(trial)
        if not reasons and chosen is None:
            parts = _parts(req, f, variant["feature"], size, screw, sample)
            steps, findings = _steps(req, f, parts, screw)
            trial["findings"] = findings
            if steps:
                chosen = len(trials)-1
            else:
                reasons.append("part_rules")
    return dict(ok=True, basis=f.basis, sample=sample, stock=stock, blanks=trials, trial_index=chosen,
                trial_steps=steps, geometry_only=True, thread_verified=False, motion_authorized=False,
                production_release=False, purchase_authorized=False, native_verified=False,
                selection_review=dict(status="screening_only", preferred=[]),
                scope="rectangular_trial_with_rotating_envelope",
                unresolved=["背面退让区未在试块上切除", "密封、强度、预紧、防松、工具与周边件",
                            "实际牙型及有效牙损失、制造偏差、供货与整批成本"])
