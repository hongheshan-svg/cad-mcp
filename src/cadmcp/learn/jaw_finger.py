"""Independent XZ side-profile construction and machining replay of a stepped finger."""
from hashlib import sha256
import math

from ..stepped_joint import _numbers
from ..traverse_trial import _walls
from .backed_joint import _EPS, _passage, _same
from .backed_pattern import _replay
from .channel_export import _solid
from .plate_bore_map import _ends
from .slot_bridge import _box
from .step_change import _cut_shape, _difference
from .step_pair import _bounds, _read, _require_solid, _volume, _write_step


def _stock(*, reach_mm, nose_mm, width_mm, tip_mm, root_mm, transition_mm,
           mount_mm, bore_mm, pitch_mm):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.gp import gp_Pnt, gp_Vec

    _numbers([reach_mm, nose_mm, width_mm, tip_mm, root_mm, transition_mm,
              mount_mm, bore_mm, pitch_mm], 9)
    if (not 0 < transition_mm <= reach_mm or not 0 < tip_mm < root_mm or nose_mm <= 0
            or not 0 < bore_mm < min(pitch_mm, mount_mm-pitch_mm, width_mm)):
        raise ValueError("invalid finger step or mounting bore limits")
    x0, x1, x2 = -nose_mm, transition_mm, reach_mm+mount_mm
    wire = BRepBuilderAPI_MakePolygon()
    for x, z in [(x0, 0.), (x2, 0.), (x2, root_mm), (x1, root_mm), (x1, tip_mm), (x0, tip_mm)]:
        wire.Add(gp_Pnt(x, -width_mm/2, z))
    wire.Close()
    face = BRepBuilderAPI_MakeFace(wire.Wire()).Face()
    blank = _require_solid(BRepPrimAPI_MakePrism(face, gp_Vec(0., width_mm, 0.)).Shape())
    if not _same(_volume(blank), width_mm*((x1-x0)*tip_mm+(x2-x1)*root_mm)):
        raise ValueError("finger side-profile volume mismatch")
    tools = [((reach_mm+(mount_mm+s*pitch_mm)/2, 0.), bore_mm, 0., root_mm) for s in (-1, 1)]
    return blank, tools


def make_finger(**dims):
    blank, tools = _stock(**dims)
    return _replay(blank, tools, restore=False)


def export_finger(**dims) -> tuple[bytes, dict]:
    """Check both bores on the saved body, then fill them to recover the side profile."""
    blank, tools = _stock(**dims)
    original = _replay(blank, tools, restore=False)
    raw = _write_step(original)
    saved = _read(raw)
    diff = _difference(original, saved)
    walls, ends = _walls(saved, 2), _ends(saved)
    if not diff["same_solid"] or len(walls) != 2:
        raise ValueError("changed stepped finger on STEP readback")
    holes = []
    for axis, diameter, low, high in tools:
        bore = _passage(axis, walls, ends, 1, "mount")
        if math.dist((bore["diameter_mm"], *bore["span_mm"]), (diameter, low, high)) > 2*_EPS:
            raise ValueError("changed mounting bore size or span")
        holes.append(bore)
    restored = _replay(saved, reversed(tools), restore=True)
    if not _difference(blank, restored)["same_solid"]:
        raise ValueError("inverse hole replay differs from the nominal finger stock")
    return raw, dict(passed=True, readback=True, same_solid=True, difference=diff, solid_count=1,
                     sha256=sha256(raw).hexdigest(), bounds_mm=_bounds(saved), volume_mm3=_volume(saved),
                     holes=holes, inverse_same_solid=True, native_verified=False, production_release=False)


def replay_finger(ops):
    """Machine the actual SW operation stream without using the PartSpec or side profile."""
    try:
        return _machine(iter(op if isinstance(op, dict) else op.to_dict() for op in ops))
    except (AttributeError, KeyError, TypeError, IndexError, ArithmeticError) as exc:
        raise ValueError("malformed stepped finger operations") from exc


def _machine(stream):
    from .step_access import _cylinder

    def take(code, **fields):
        op = next(stream, None)
        if (not op or op["op"] != code or not isinstance(op["args"], dict)
                or any(op["args"].get(k) != v for k, v in fields.items())):
            raise ValueError(f"expected finger operation {code} {fields}")
        return op["args"]

    def check(values, expected):
        if math.dist(_numbers(values, len(expected)), expected) > 1e-5:
            raise ValueError("finger geometry disagrees with the registered dimensions")

    take("new_document", kind="part")
    take("set_units", system="MMGS")
    p = {}
    for _ in range(9):
        entry = take("add_global_variable")
        name = entry["name"]
        lhs, _, rhs = entry["equation"].partition("=")
        value = float(rhs)
        if name in p or lhs.strip() != f'"{name}"' or not math.isfinite(value) or value <= 0:
            raise ValueError("invalid or duplicate finger variable")
        p[name] = value
    if (p["Transition"] > p["Reach"] or p["Tip"] >= p["Root"]
            or p["Bore"] >= min(p["Pitch"], p["Mount"]-p["Pitch"], p["Width"])):
        raise ValueError("invalid finger step or mounting limits")
    take("set_material")
    take("set_custom_properties")

    def rectangle(sketch, end):
        rect = take("sketch_center_rectangle", sketch=sketch)
        x, y = _numbers(rect["center"], 2)
        w, h = _numbers([rect["width"], rect["height"]], 2)
        check([x-w/2, x+w/2, y, h], [-p["Nose"], end, 0., p["Width"]])
        return x-w/2, x+w/2, y-h/2, y+h/2

    take("sketch_on_plane", sketch="SK_Base", plane="Front Plane")
    x0, x1, y0, y1 = rectangle("SK_Base", p["Reach"]+p["Mount"])
    profile = take("dimension_profile", sketch="SK_Base")
    dims = {d["name"]: d for d in profile["dims"]}
    center = (x0+x1)/2
    if (len(dims) != len(profile["dims"]) or set(dims) - {"width", "height", "center_x"}
            or dims["width"]["link"] != '"Nose"+"Reach"+"Mount"' or dims["height"]["link"] != '"Width"'):
        raise ValueError("invalid finger stock dimensions")
    check([dims["width"]["value"], dims["height"]["value"], dims.get("center_x", {}).get("value", 0.)],
          [x1-x0, y1-y0, abs(center)])
    base = take("extrude_boss", feature="Base", sketch="SK_Base", depth_equation='"Root"')
    root = base["depth"]
    check([root], [p["Root"]])
    body = _box(x0, x1, y0, y1, 0., root)

    def top(sketch, start):
        face = take("sketch_on_face", sketch=sketch, face="top")
        x, y, z = _numbers(face["ray_from"], 3)
        check([face["plane_coord"], z], [root, root+.5])
        if not (start < x < x1 and y0 < y < y1 and tuple(face["ray_dir"]) == (0, 0, -1)):
            raise ValueError("finger selection ray misses the full-height face")
        return face["plane_coord"]

    z = top("SK_Step", x0)
    rect = rectangle("SK_Step", p["Transition"])
    step = take("extrude_cut", sketch="SK_Step", feature="Step", end="blind")
    check([step["depth"]], [root-p["Tip"]])
    if step.get("draft_deg"):
        raise ValueError("drafted finger step")
    body = _solid(_cut_shape(body, _box(*rect, z-step["depth"], z)))
    z = top("SK_Mounts", rect[1])
    circles = take("sketch_circles", sketch="SK_Mounts")
    diameter = circles["diameter"]
    check([diameter], [p["Bore"]])
    take("hole_sketch_dimensions", sketch="SK_Mounts", diameter=diameter)
    bore = take("extrude_cut", sketch="SK_Mounts", feature="Mounts", end="through_all")
    check([bore["depth"]], [root])
    if bore.get("draft_deg") or len(circles["points"]) != 2:
        raise ValueError("expected two straight through bores in the finger")
    for point, sign in zip(sorted(circles["points"]), (-1, 1), strict=True):
        check(point, [p["Reach"]+(p["Mount"]+sign*p["Pitch"])/2, 0., z])
        body = _solid(_cut_shape(body, _cylinder(point, (0., 0., -1.), diameter/2, 0., root+1.)))
    origin = take("coordinate_system", feature="CS_Origin")
    for key in ("origin", "rotate_deg"):
        check(origin[key], [0., 0., 0.])
    for feature, height, sign in (("MP_Top", root, 1.), ("MP_Bottom", 0., -1.)):
        datum = take("ref_plane_coincident", feature=feature)
        check(datum["point"], [0., 0., height])
        check(datum["normal"], [0., 0., sign])
    take("rebuild", force=True)
    take("collect_feature_errors")
    take("measure_mass")
    take("save_as", ext=".SLDPRT")
    if any(True for _ in stream):
        raise ValueError("unexpected operation after finger save")
    return body
