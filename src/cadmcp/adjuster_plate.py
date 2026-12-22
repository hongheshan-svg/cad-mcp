"""Drive a new editable trial plate from the measured stock and tool path."""

from typing import Literal

from pydantic import Field, FiniteFloat, model_validator

from .adjuster_relief import AdjusterRelief
from .drawing_delivery import Label
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .trial_project import TrialUse


class PlateThread(Strict):
    basis: Label
    size: Label
    centers_mm: list[tuple[FiniteFloat, FiniteFloat]] = Field(min_length=1, max_length=64)


class AdjusterPlate(Strict):
    relief: AdjusterRelief
    project: Label
    title: Label
    part_no: Label
    material: Label
    material_density_kg_m3: FiniteFloat | None = Field(None, gt=0)
    review_notes: list[Label] = Field(default_factory=list, max_length=6)
    surface_treatment: Label
    quantity: int = Field(default=1, strict=True, gt=0)
    stock_kind: Literal["rect", "stepped_polygon"] = "rect"
    threads: list[PlateThread] = Field(default_factory=list, max_length=32,
                                       description="分组登记有独立依据的通螺孔，XY 为输入背板坐标")

    @model_validator(mode="after")
    def select(self):
        if self.relief.export_cutter_mm is None:
            raise ValueError("select the trial cutter explicitly")
        if self.threads and self.stock_kind != "stepped_polygon":
            raise ValueError("thread registration requires the stepped plate workflow")
        return self


def register(bounds):
    """Rotate the board about Y. Moving the cutting face to +Z also reverses X."""
    (x0, y0, z0), (x1, y1, z1) = bounds
    if abs(y1) > 1e-6 or abs(z0) > 1e-6:
        raise ValueError("expected board face Z=0 and open end Y=0")
    return [[-1., 0., 0., (x0+x1)/2], [0., 1., 0., -(y0+y1)/2],
            [0., 0., -1., z1], [0., 0., 0., 1.]]


def stock_spec(q, bounds, walls):
    transform = register(bounds)
    length, width, thick = [round(hi-lo, 6) for lo, hi in zip(*bounds)]
    params = dict(Length=length, Width=width, Thick=thick)
    groups = {}
    if len(walls) > 64:
        raise ValueError("expected at most 64 independent through bores")
    for x, y, d, start, end in sorted(walls):
        if abs(start) > 1e-6 or abs(end-thick) > 1e-6:
            raise ValueError("partial or stepped cylinder in stock")
        groups.setdefault(d, []).append((round(transform[0][3]-x, 6), round(y+transform[1][3], 6)))
    features = []
    for i, (diameter, points) in enumerate(sorted(groups.items()), 1):
        size = f"Bore{i}"
        params[size] = diameter
        features.append(dict(name=f"Holes{i}", feature="hole", type="simple", face="top", size=size,
                             depth="through", positions=sorted(points)))
    return PartSpec(name="AdjusterPlate", title=q.title, part_no=q.part_no, material=q.material,
                    material_density_kg_m3=q.material_density_kg_m3,
                    surface_treatment=q.surface_treatment, parameters=params, features=features,
                    base=dict(type="extrude", thickness="Thick",
                              profile=dict(shape="rect", width="Length", height="Width")))


def stepped_spec(q, matrix, measured, outline, shoulder):
    """Rebuild measured cuts, with explicitly registered threads only."""
    from .standards import tap_drill

    (x0, y0, z0), (x1, y1, z1) = measured["bounds_mm"]
    length, width, thick = [round(v, 6) for v in (x1-x0, y1-y0, z1-z0)]
    t, line = shoulder
    params = dict(Length=length, Width=width, Thick=thick, RearDepth=round(thick-t, 6),
                  RearRun=round(line-y0, 6))

    def xy(pair):
        return round(matrix[0][3]-pair[0], 6), round(matrix[1][3]+pair[1], 6)

    points = [xy(point) for point, _ in outline]
    if sum(a*d-b*c for (a, b), (c, d) in zip(points, points[1:]+points[:1])) < 0:
        points.reverse()
    features = [dict(feature="pocket", name="RearStep", face="bottom", depth="RearDepth",
                     profile=dict(shape="rect", width="Length+2", height="RearRun+1",
                                  center=[0, "(RearRun-Width-1)/2"]))]
    taps = {}
    for group in q.threads:
        for center in group.centers_mm:
            key = xy(center)
            if key in taps:
                raise ValueError("duplicate thread position")
            taps[key] = group.size
    groups = {}
    if not measured["passed"] or len(measured["bores"])+len(measured["slots"]) > 128:
        raise ValueError("unsupported or excessive plate openings")
    for h in measured["bores"]+measured["slots"]:
        pos = xy(h["center_mm"])
        if (not h["through"] or h.get("kind", "simple") != "simple"
                or abs(h["span_mm"][0]) > 1e-6):
            raise ValueError("expected plain through openings")
        if "width_mm" in h:
            key = ("slot", h["width_mm"], h["center_distance_mm"], (-h["angle_deg"]) % 180)
        elif tap := taps.pop(pos, None):
            if abs(tap_drill(tap)-h["diameter_mm"]) > 1e-6:
                raise ValueError("registered thread pilot mismatch")
            key = ("tapped", tap, 0., 0.)
        else:
            key = ("simple", h["diameter_mm"], 0., 0.)
        groups.setdefault(key, []).append(pos)
    if taps:
        raise ValueError("thread position missing from source")
    for i, ((kind, size, span, angle), sites) in enumerate(sorted(groups.items()), 1):
        if kind != "tapped":
            params[f"Bore{i}"] = size
            size = f"Bore{i}"
        features.append(dict(feature="hole", name=f"Opening{i}", type=kind, size=size,
                             face="top", slot_length=span or None, slot_angle=angle,
                             positions=sorted(sites)))
    # Drive the outline and corresponding finished edge selections together.
    xs = sorted({abs(x) for x, y in points if abs(x) != length/2})
    ys = sorted({y for x, y in points if abs(y) != width/2})
    params.update({f"RimX{i}": x for i, x in enumerate(xs)})
    params.update({f"RimY{i}": y for i, y in enumerate(ys)})

    def vertex(site):
        x, y = site
        a = "Length/2" if abs(x) == length/2 else f"RimX{xs.index(abs(x))}"
        b = ("Width/2" if y > 0 else "-Width/2") if abs(y) == width/2 else f"RimY{ys.index(y)}"
        return ("-" if x < 0 else "")+a, b

    rounds = {}
    for point, radius in outline:
        if radius:
            z = "(Thick+RearDepth)/2" if point[1] < line else "Thick/2"
            rounds.setdefault(radius, []).append((*vertex(xy(point)), z))
    for i, (r, sites) in enumerate(sorted(rounds.items()), 1):
        features.append(dict(feature="fillet", name=f"Rounds{i}", edges="points", size=r, points=sorted(sites)))
    return PartSpec(name="AdjusterPlate", title=q.title, part_no=q.part_no, material=q.material,
                    material_density_kg_m3=q.material_density_kg_m3,
                    surface_treatment=q.surface_treatment, parameters=params, features=features,
                    base=dict(type="extrude", thickness="Thick",
                              profile=dict(shape="polygon", points=list(map(vertex, points)))))


def with_slot(stock, transform, candidate):
    x, y = candidate["center_end_mm"]
    data = stock.model_dump(mode="json")
    # The far cap of the sketch is outside the plate. Only the inner
    # semicircle and the parallel walls define the finished dimensions.
    data["parameters"].update(SlotX=round(transform[0][3]-x, 6), SlotRun=round(-y, 6),
                              SlotWidth=candidate["cutter_mm"], SlotDepth=candidate["depth_mm"])
    data["features"].append(dict(feature="pocket", name="HeadRelief", face="top", depth="SlotDepth",
                                 profile=dict(shape="slot", angle=90., width="SlotWidth",
                                              length="SlotWidth+SlotRun+1",
                                              center=["SlotX", "(Width-SlotRun+1)/2"])))
    return PartSpec.model_validate(data)


def trial_use(q, part):
    p = part.parameters
    scale = next((s for s in (5, 2, 1, .5) if p["Length"]*s <= 160
                  and (p["Width"]+p["Thick"])*s <= 130), "auto")
    notes = ["通孔按原实体复原，螺纹和配合待核。"] if len(part.features) > 1 else []
    stepped = q.stock_kind == "stepped_polygon"
    if stepped:
        notes = ["孔表按登记及底孔复原，螺纹和配合待核。",
                 "背面自下端铣至 [[=RearRun]] mm，深 [[=RearDepth]] mm。"]
    notes.append("俯视图槽中心距左端 [[=Length/2+SlotX]] mm。")
    notes.extend(q.review_notes)
    notes.append("仅作装配间隙试算，强度待核，禁止投产。")
    drawing = DrawingSpec(model=part.name, scale="auto" if stepped else scale,
                          sheet="A1" if stepped else "A3", orientation="landscape",
                          hole_table=stepped, sections="auto", part_left_reserve_mm=25,
                          title_block=dict(Project=q.project, revision="TRIAL", designer="AI"), notes=notes)
    return TrialUse(source=q.part_no, quantity=q.quantity, part=part, drawing=drawing)
