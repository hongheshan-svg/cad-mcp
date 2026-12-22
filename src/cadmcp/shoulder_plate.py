"""Parametric machining plan for a plate retained against a single guide flank."""
import math

from .ir import DrawingSpec, PartSpec
from .ir.resolve import resolve_part
from .rules import check_part


def _shift(value):
    return f"({value})+ShoulderLift"


def _revision(source, q, drive_x, drive_z, lift, stations, side):
    """Move the stock origin down and keep the finished top as machining datum."""
    design = q.design
    data = source.model_dump(mode="json", exclude_unset=True)
    if (source.category != "machined" or source.base.type != "extrude" or
            source.references or source.datums or source.tolerances or source.roughness or
            source.auto_precision or source.cylinder_seat or source.properties or source.gear):
        raise ValueError("require an independent machined plate without attached references or properties")
    if source.name.casefold() == design.name.casefold() or source.part_no.casefold() == design.part_no.casefold():
        raise ValueError("provide distinct trial file name and part number")
    base = data["base"]
    params = data.setdefault("parameters", {})
    if any(k.casefold().startswith("shoulder") for k in params):
        raise ValueError("reserved Shoulder parameter prefix")
    params.update(ShoulderLift=round(lift, 7), ShoulderWidth=q.pad_width_mm, ShoulderLength=q.pad_length_mm)
    base["thickness"] = _shift(base["thickness"])
    data.update(kind="part", name=design.name, part_no=design.part_no, title=design.title)
    features = data["features"]
    bottom = []
    for i, (feature, item) in enumerate(zip(source.features, features, strict=True)):
        if feature.feature == "pocket":
            if feature.face == "bottom":
                bottom.append(i)
            elif feature.face != "top" or feature.depth != "through":
                raise ValueError("only through windows above a single bottom groove")
        elif feature.feature == "hole":
            if feature.face == "bottom":
                raise ValueError("cannot move a hole referenced to removed bottom stock")
            if feature.face != "top":
                if item.get("positions"):
                    for point in item["positions"]:
                        point[1] = _shift(point[1])
                elif item.get("pattern", {}).get("kind") == "grid":
                    origin = item["pattern"]["origin"]
                    origin[1] = _shift(origin[1])
                else:
                    raise ValueError("require explicit or grid side holes")
        elif feature.feature in ("fillet", "chamfer"):
            if feature.edges == "points":
                for point in item["points"]:
                    point[2] = _shift(point[2])
            elif feature.edges != "outer_vertical":
                raise ValueError("unsupported edge reference on shoulder plate")
        else:
            raise ValueError("unsupported shoulder plate feature")
    if len(bottom) != 1:
        raise ValueError("require one bottom groove")
    index, = bottom
    groove = features[index]
    groove["depth"] = _shift(groove["depth"])
    along_x = design.travel_axis.endswith("x")
    span, across = ("width", "height") if along_x else ("height", "width")
    span_dim, across_dim = base["profile"][span], base["profile"][across]
    width = groove["profile"][across]
    center = groove["profile"].get("center", [0, 0])[int(along_x)]
    positive = side == "plus_x"
    sign = (1 if positive else -1)*drive_x
    low = f"({center})-({width})/2"
    high = f"({center})+({width})/2"
    start = low+"-ShoulderWidth" if sign < 0 else low
    end = high+"+ShoulderWidth" if sign > 0 else high
    cuts = []

    def pocket(a, b, c, d):
        mid = [f"(({a})+({b}))/2", f"(({c})+({d}))/2"]
        profile = {"shape": "rect", span: f"({b})-({a})", across: f"({d})-({c})",
                   "center": mid if along_x else mid[::-1]}
        cuts.append(dict(feature="pocket", name=f"ShoulderCut{len(cuts)+1}", face="bottom",
                         depth="ShoulderLift", profile=profile))

    left, right = f"-({span_dim})/2", f"({span_dim})/2"
    pocket(left, right, f"-({across_dim})/2", start)
    pocket(left, right, end, f"({across_dim})/2")
    c, d = (start, low) if sign < 0 else (high, end)
    for i, mid in enumerate(sorted(drive_z*z for z in stations)):
        key = f"ShoulderStation{i+1}"
        params[key] = round(mid, 7)
        pocket(left, key+"-ShoulderLength/2", c, d)
        left = key+"+ShoulderLength/2"
    pocket(left, right, c, d)
    features[index+1:index+1] = cuts
    return PartSpec(**data)


def shoulder_specs(q, report, bounds):
    design = q.design
    source = PartSpec.model_validate(design.source_part)
    part = resolve_part(source)
    if (part.base_type != "extrude" or part.profile.shape != "rect" or part.profile.data["corner_radius"]
            or any(p["profile"].shape != "rect" or p["profile"].data["corner_radius"]
                   or p["at"] is not None or "entry_flare" in p for p in part.pockets)):
        raise ValueError("require rectangular plate, open straight groove and rectangular through windows")
    grooves = [p for p in part.pockets if p["face"] == "bottom"]
    if len(grooves) != 1:
        raise ValueError("require one bottom groove")
    groove, = grooves
    axis = design.travel_axis
    x_axis = axis.endswith("x")
    dz = 1 if axis.startswith("+") else -1
    dx = dz if x_axis else -dz
    lo, hi = bounds
    x, z = (lo[0]+hi[0])/2, (lo[2]+hi[2])/2
    a, b, c, d = groove["profile"].bbox2d
    u, v, p, r = (a, b, c, d) if x_axis else (c, d, a, b)
    length = hi[2]-lo[2]
    widths = sorted([x+dx*p, x+dx*r])
    wall = widths[int(report["side"] == "plus_x")]
    if (groove["through"] or math.dist([u, v, wall, groove["depth"]],
            [-length/2, length/2, report["plane_x_mm"], report["initial_depth_mm"]]) > 1e-5):
        raise ValueError("source groove does not match measured locating side")
    lift = q.height_mm-groove["depth"]
    stations = [(row["lo_mm"][2]+row["hi_mm"][2])/2-z for row in report["blocks"]]
    trial = _revision(source, q, dx, dz, lift, stations, report["side"])
    result = resolve_part(trial)
    transform = [[0, dx, 0, x] if x_axis else [dx, 0, 0, x], [0, 0, 1, hi[1]-result.thickness],
                 [dz, 0, 0, z] if x_axis else [0, dz, 0, z], [0, 0, 0, 1]]
    # Cut across a pad, not down the empty space between two blocks.
    section = dict(kind="full", view="left" if x_axis else "front",
                   at=[result.parameters["ShoulderStation1"]], label="A")
    drawing = DrawingSpec(model=trial.name, sheet="A2", orientation="landscape", scale=design.scale,
                          projection="first_angle", hole_table=any(h.face == "top" for h in result.holes),
                          sections=[section],
                          views=[dict(type=t) for t in ("front", "top", "bottom", "left", "back", "iso")],
                          title_block=dict(designer="AI", revision="T1"),
                          notes=["新制一体试件，禁止采购、加工或运行。核对原孔系、公差与定位面。",
                                 f"背面留 {len(stations)} 处 {q.pad_length_mm:g}×{q.pad_width_mm:g} 高 {lift:g}，"
                                 f"从滑块安装面起肩高 {q.height_mm:g}。核根圆角及刀具进退。",
                                 "侧面名义贴合面积仅作几何比较。另核载荷、预紧和实际装拆空间。"])
    extra = math.prod(part.bbox.size[:2])*lift
    record = dict(part=trial.model_dump(mode="json", exclude_unset=True),
                  drawing=drawing.model_dump(mode="json", exclude_unset=True) | {"kind": "drawing"},
                  drive_from_part_mm=transform, rules=check_part(result), mass_kg=result.mass_kg,
                  source_mass_kg=part.mass_kg, extra_blank_mm3=extra, extra_blank_kg=extra*part.mass_kg/part.volume_mm3,
                  machining_allowance_included=False, native_verified=False, production_release=False)
    return record, result
