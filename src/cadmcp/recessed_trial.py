"""Editable datum, pilot and two-level slot dimensions for a trial mounting plate."""
from typing import Literal

from pydantic import Field, FiniteFloat

from .drawing_delivery import Label
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .port_order import FixedPart
from .slot_layout import Length
from .standards import tap_drill
from .trial_project import TrialUse


class BoreRegister(Strict):
    basis: Label
    centers_mm: list[tuple[FiniteFloat, FiniteFloat]] = Field(min_length=1, max_length=64)
    kind: Literal["plain", "through_tap", "unconfirmed"]
    diameter_mm: FiniteFloat = Field(gt=0)
    thread: Label | None = None
    depth_notes_mm: dict[Label, FiniteFloat] = Field(default_factory=dict, max_length=8)


class RearBoreRegister(BoreRegister):
    kind: Literal["plain"]
    thread: None = None
    rear_counterbore_mm: tuple[Length, Length] = Field(description="沉槽背面圆沉孔的直径与深度，贯穿杆孔仍填 diameter_mm")


class PrintedMass(Strict):
    mass_kg: FiniteFloat = Field(gt=0)
    increment_kg: FiniteFloat = Field(gt=0, description="旧图显示的末位分度，按四舍五入比较")


class RecessedTrial(Strict):
    plate: FixedPart
    project: Label
    part_no: Label
    title: Label
    material: Label
    material_density_kg_m3: FiniteFloat | None = Field(default=None, gt=0)
    surface_treatment: Label
    printed_mass: PrintedMass | None = None
    slot_depth_note_mm: FiniteFloat | None = Field(default=None, gt=0)
    bores: list[BoreRegister | RearBoreRegister] = Field(
        max_length=64, description="登记全部圆孔，中心取装配位姿后的 XY 坐标，底孔不推定螺纹")
    sheet: Literal["auto", "A4", "A3", "A2", "A1", "A0"] = "auto"
    review_notes: list[Label] = Field(default_factory=list, max_length=4)


def trial_spec(q, bounds, cut, slots, walls):
    (x0, y0, z0), (x1, y1, z1) = bounds
    length, width, thick = [round(b-a, 6) for a, b in zip(*bounds, strict=True)]
    first = slots[0]
    sign = 1 if first["head_z_mm"][1] > first["slot_z_mm"][1] else -1
    tx, ty = -(x0+x1)/2, -sign*(y0+y1)/2
    matrix = [[1., 0., 0., tx], [0., sign, 0., ty], [0., 0., sign, z1 if sign < 0 else -z0], [0., 0., 0., 1.]]

    def xy(x, y):
        return round(x+tx, 6), round(sign*y+ty, 6)

    params = dict(Length=length, Width=width, Thick=thick, Corner=cut,
                  SlotWidth=first["slot_width_mm"], HeadWidth=first["head_width_mm"],
                  Pitch=first["pitch_mm"], HeadDepth=round(first["head_z_mm"][1]-first["head_z_mm"][0], 6))
    angle = first["angle_deg"]
    if any(any(s[k] != first[k] for k in ("angle_deg", "pitch_mm", "slot_width_mm", "head_width_mm"))
           for s in slots):
        raise ValueError("expected a single equal recessed slot pattern")
    points = [("-Length/2+Corner", "-Width/2"), ("Length/2-Corner", "-Width/2"),
              ("Length/2", "-Width/2+Corner"), ("Length/2", "Width/2-Corner"),
              ("Length/2-Corner", "Width/2"), ("-Length/2+Corner", "Width/2"),
              ("-Length/2", "Width/2-Corner"), ("-Length/2", "-Width/2+Corner")]
    features, positions = [], []
    for i, (x, y) in enumerate(sorted(xy(*s["center_mm"]) for s in slots), 1):
        center = (f"SlotX{i}", f"SlotY{i}")
        params[center[0]], params[center[1]] = x, y
        positions.append(center)
        features.append(dict(feature="pocket", name=f"Seat{i}", face="top", depth="HeadDepth",
                             profile=dict(shape="slot", width="HeadWidth", length="Pitch+HeadWidth",
                                          center=center, angle=angle)))
    features.append(dict(feature="hole", name="Travel", face="top", type="slot", positions=positions,
                         size="SlotWidth", slot_length="Pitch", slot_angle=angle))
    remaining = list(walls)
    issues, notes = [], []
    if q.slot_depth_note_mm is not None and abs(q.slot_depth_note_mm-thick) > 1e-6:
        issues.append("slot_depth_disagreement")
        notes.append(f"原标槽深{q.slot_depth_note_mm:g}与板厚不符，仅按实测通槽。")
    for i, row in enumerate(q.bores, 1):
        tapped = row.kind == "through_tap"
        if (tapped and not row.thread) or (row.kind == "plain" and row.thread):
            raise ValueError("thread registration and bore kind disagree")
        if row.thread and abs(tap_drill(row.thread)-row.diameter_mm) > 1e-6:
            raise ValueError("wrong tap pilot diameter")
        if any(v <= 0 for v in row.depth_notes_mm.values()):
            raise ValueError("depth notes must be positive")
        conflict = any(abs(v-thick) > 1e-6 for v in row.depth_notes_mm.values())
        if conflict or row.kind == "unconfirmed":
            issues.append(f"Bore{i}:" + ("depth_disagreement" if conflict else "unconfirmed"))
            tapped = False
            tag = f"{row.thread} 底孔Φ{row.diameter_mm:g}" if row.thread else f"Φ{row.diameter_mm:g}"
            notes.append(f"{len(row.centers_mm)}×{tag} " + ("标注深度冲突，仅保留孔形。" if conflict else "用途待核，勿加工。"))
        layers = [(row.diameter_mm, z0, z1)]
        coords, options = [], {}
        kind, face = ("tapped" if tapped else "simple"), "top"
        if isinstance(row, RearBoreRegister):
            # The rear is opposite the slot heads. Match both STEP segments in
            # assembly coordinates before transforming centres to the part frame.
            diameter, depth = row.rear_counterbore_mm
            if diameter <= row.diameter_mm or depth >= thick:
                raise ValueError("invalid rear counterbore diameter or depth")
            if sign > 0:
                layers = [(diameter, z0, z0+depth), (row.diameter_mm, z0+depth, z1)]
            else:
                layers = [(row.diameter_mm, z0, z1-depth), (diameter, z1-depth, z1)]
            d, h = f"RearDiameter{i}", f"RearDepth{i}"
            params[d], params[h] = diameter, depth
            kind, face = "counterbore", "bottom"
            options["counterbore"] = dict(diameter=d, depth=h)
        for x, y in row.centers_mm:
            for layer in layers:
                hits = [w for w in remaining if all(abs(a-b) <= 1e-6 for a, b in
                        zip(w, (x, y, *layer), strict=True))]
                if len(hits) != 1:
                    raise ValueError("missing, repeated or mismatched registered bore")
                remaining.remove(hits[0])
            coords.append(xy(x, y))
        size = row.thread
        if not tapped:
            size = f"Diameter{i}"
            params[size] = row.diameter_mm
        features.append(dict(feature="hole", type=kind, name=f"Bore{i}", size=size, face=face,
                             positions=sorted(coords), **options))
    if remaining:
        raise ValueError("unregistered round opening")
    part = PartSpec(name="RecessedPlate", title=q.title, part_no=q.part_no, material=q.material,
                    material_density_kg_m3=q.material_density_kg_m3, surface_treatment=q.surface_treatment,
                    parameters=params, features=features, base=dict(type="extrude", thickness="Thick",
                    profile=dict(shape="polygon", points=points)))
    drawing = DrawingSpec(model=part.name, sheet=q.sheet, orientation="landscape", hole_table=False,
                          sections="auto", part_left_reserve_mm=25,
                          title_block=dict(Project=q.project, revision="TRIAL", designer="AI"),
                          notes=["沉槽与通槽端心重合，槽底余厚 [[=Thick-HeadDepth]] mm。",
                                 *notes, *q.review_notes, "装配、强度及加工条件待核，禁止投产。"])
    return TrialUse(source=q.part_no, part=part, drawing=drawing), matrix, issues
