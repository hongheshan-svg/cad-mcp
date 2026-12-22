"""Explain two coaxial model overlaps and verify a local installed gauge assembly."""
import math
from pathlib import Path

from pydantic import Field

from .cylinder_trial import match_bodies, signature
from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .ir import AssemblySpec, DrawingSpec
from .ir.assembly_resolve import euler_xyz, matmul
from .ir.common import Strict
from .jaw_contact import _difference
from .learn.guide_travel import GuideReadback, match_guide_trial
from .learn.step_pair import _bounds, _common, _overlap, _volume
from .learn.tap_overlap import tap_partition
from .locknut_access import EPS
from .traverse_trial import _walls


class InstalledTrial(Strict):
    part_no: Label
    rod_deg: float = Field(ge=0, lt=360, allow_inf_nan=False)
    nut_deg: float = Field(ge=0, lt=360, allow_inf_nan=False)
    supports: list[Label] = Field(default_factory=list, max_length=6)
    static_supports: dict[Label, RouteExport] = Field(default_factory=dict, max_length=6)
    readback: GuideReadback | None = None
    printed_exports: dict[Label, RouteExport] | None = Field(None, min_length=5, max_length=11)


def _cut(a, b):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepCheck import BRepCheck_Analyzer

    op = BRepAlgoAPI_Cut(a, b)
    if not op.IsDone() or op.Shape().IsNull() or not BRepCheck_Analyzer(op.Shape()).IsValid():
        raise ValueError("invalid annulus cut")
    return op.Shape()


def _loss(shape):
    from OCP.TopAbs import TopAbs_SOLID
    from .jaw_fit import _each

    return [dict(volume_mm3=_volume(body), x_mm=[p[0] for p in _bounds(body)])
            for body in _each(shape, TopAbs_SOLID)]


def explain_ring(rod, receiver, start, end, diameter, bore):
    """Independently account for both edges, even if their missing regions cross."""
    from .learn.step_access import _cylinder

    if not end > start or not 0 < bore < diameter:
        raise ValueError("require a positive axial interval and distinct radii")
    entry, axis = (start, 0., 0.), (1., 0., 0.)
    length = end-start
    outer = _cylinder(entry, axis, diameter/2, 0., length)
    ring = _cut(outer, _cylinder(entry, axis, bore/2, -1., length+1.))
    volume, hit = _overlap(rod, receiver)
    partition = tap_partition(entry, axis, diameter/2, bore/2, length, (hit, volume) if volume else None)
    absent_rod, absent_receiver = _cut(ring, rod), _cut(ring, receiver)
    a, b = _loss(absent_rod), _loss(absent_receiver)
    shared = _common(absent_rod, absent_receiver) if a and b else 0.
    predicted = partition["expected_annulus_mm3"]-sum(x["volume_mm3"] for x in a+b)+shared
    if abs(predicted-partition["inside_mm3"]) > EPS:
        raise ValueError("annulus reconstruction differs from exact intersection")
    return dict(**partition, interval_mm=[start, end], diameter_mm=diameter, bore_mm=bore,
                rod_losses=a, receiver_losses=b, shared_loss_mm3=shared, predicted_inside_mm3=predicted,
                measured=signature(hit) if volume else None, thread_verified=False,
                confined_to_ring=volume > EPS and partition["outside_mm3"] <= EPS)


def explain_seat(report, rod, seated, joint):
    start = report["tip_to_joint_plane_mm"]
    end = report["inferred_extension_mm"]
    diameter = report["seated"]["diameter_mm"]
    joint_hit = explain_ring(rod, joint, start, end, diameter, report["bore_mm"])
    lo, hi = _bounds(seated)
    walls = [w for w in _walls(seated, 0) if math.hypot(*w[:2]) < EPS and w[2] < diameter]
    if len(walls) != 1 or abs(hi[0]-start) > EPS:
        raise ValueError("need one coaxial locknut bore and a matching seat")
    nut_hit = explain_ring(rod, seated, round(lo[0], 6), start, diameter, walls[0][2])
    return dict(joint=joint_hit, internal_nut=nut_hit, thread_verified=False,
                production_release=False, scope="smooth_solid_intersections")


def _coincident(hit, expected):
    place = hit["location"]
    return (math.isclose(hit["volume_mm3"], expected["volume_mm3"], abs_tol=.001, rel_tol=0.)
            and math.dist(place["body_box_mm"], expected["box_mm"]) <= .001
            and math.dist(place["centroid_mm"], expected["center_mm"]) <= .001)


def _review(plan, q, refs, load, records, expected):
    comparison = {}
    if q.printed_exports:
        if set(q.printed_exports) != set(refs):
            raise ValueError("need all printed references")
        for role, (source, count) in refs.items():
            final = q.printed_exports[role]
            name = Path(source.native).name
            if (Path(final.native).name != name or final.configuration != source.configuration
                    or records["structure"]["native_sha256"].get(final.native) != final.native_sha256):
                raise ValueError("printed reference mismatch")
            before, after = load(source, count), load(final, count)
            order = match_bodies(before, [signature(s) for s in after])
            errors = [_difference(s, after[i]) for s, i in zip(before, order, strict=True)]
            if max(errors) > EPS:
                raise ValueError("material changed on printing")
            comparison[role] = dict(before=source.native_sha256, after=final.native_sha256,
                                    reopened_body_order=order, volume_differences_mm3=errors)
            plan["files"][name]["sha256"] = final.native_sha256
    structure, check = records["structure"], records["interference"]
    matches, digest = match_guide_trial(plan, q.readback, structure, check)
    if len(check["interferences"]) != 1:
        raise ValueError("expect only the original rod and coupler intersection")
    hit, = check["interferences"]
    if (sorted(hit["components"]) != sorted([matches["Cylinder"], matches["Coupler"]])
            or not _coincident(hit, expected)):
        raise ValueError("trial interference does not reproduce the rod and coupler intersection")
    return dict(assembly_sha256=digest, instances=matches, joint_hit=hit, printed=bool(q.printed_exports),
                component_comparison=comparison, internal_nut_checked_by_assembly=False,
                production_release=False)

def installed_trial(request, report, parts, load, records):
    q = request.trial
    screen = report["compact"].get("screen") if request.compact else report["seated"]
    if (not screen or report["conflicts"] or not report["reopened"]
            or not screen["access"]["saved_verified"] or not screen["counterhold"]["saved_verified"]
            or dict(rod_deg=q.rod_deg, nut_deg=q.nut_deg) not in screen["pairs"]):
        raise ValueError("need an unobstructed seat, reopened cylinder and two screened saved gauges")
    rings = report["rings"]
    if not all(rings[k]["confined_to_ring"] for k in ("joint", "internal_nut")):
        raise ValueError("unexplained rod material outside diagnostic annuli")
    frame = report["reference_frame_mm"]
    files, refs, components = {}, {}, []

    def add(role, ref, placement, count=1):
        name = Path(ref.native).name
        if (name.casefold() in {k.casefold() for k in files}
                or ref.native_sha256 in {r["sha256"] for r in files.values()}):
            raise ValueError("require independent trial files")
        files[name] = dict(sha256=ref.native_sha256, configuration=ref.configuration)
        refs[role] = (ref, count)
        components.append(dict(id=role, source="file:"+name, place=dict(mode="fixed", **placement)))

    def mounted(path):
        m = matmul(frame, parts[path][2])
        return dict(offset=[r[3] for r in m[:3]], rotate=euler_xyz(m))

    add("Cylinder", request.posed, mounted(request.cylinder_path), request.reference.body_count)
    add("Coupler", request.exports[request.joint_path], mounted(request.joint_path))
    add("Rail", request.exports[request.rail_path], mounted(request.rail_path))
    static = {}
    for i, path in enumerate(q.supports):
        role = f"Support{i+1}"
        ref = request.exports[path]
        if path in q.static_supports:
            copy = q.static_supports[path]
            if (Path(copy.native).name.casefold() == Path(ref.native).name.casefold()
                    or copy.native_sha256 == ref.native_sha256):
                raise ValueError("require a distinct static support")
            loss = _difference(load(ref, 1)[0], load(copy, 1)[0])
            if loss > EPS:
                raise ValueError("static support geometry differs from the installed instance")
            static[role] = dict(original_sha256=ref.native_sha256, copy_sha256=copy.native_sha256,
                                difference_mm3=loss, design_references_verified=False)
            ref = copy
        add(role, ref, mounted(path))
    for role, gauge, key, angle, ref in (
            ("Gauge", "access", "angle_deg", q.nut_deg, (request.compact or request.access).saved),
            ("Counter", "counterhold", "rod_deg", q.rod_deg, request.access.counterhold.saved)):
        place, = [row["place"] for row in screen[gauge]["directions"] if row[key] == angle]
        add(role, ref, place)
    asm = AssemblySpec(name="InstalledPair", title="杆端连接与双检具试装", part_no=q.part_no,
                       components=components)
    sheet = DrawingSpec(model=asm.name, sheet="A2", scale=.5,
                        views=[dict(type=v) for v in ("front", "top", "left", "iso")],
                        sections="none", bom_table=True, balloons=True, balloon_view="front",
                        title_block=dict(designer="AI", revision="T1"), notes=[
                            "仅供局部空间复核，禁止加工、采购或驱动设备。",
                            f"杆伸出 {report['inferred_extension_mm']:g} mm，锁母贴合为假设。",
                            f"反扭与锁母检具分别为 {q.rod_deg:g} 度和 {q.nut_deg:g} 度，从 +Y 转向 +Z。",
                            f"杆与接头相交 {rings['joint']['overlap_mm3']:.4f} 立方毫米。",
                            f"气缸内部杆与锁母相交 {rings['internal_nut']['overlap_mm3']:.4f} 立方毫米。",
                            "保留模型重叠，螺纹、强度、扭矩及实际操作另核。"])
    if guide := report.get("axis_study"):
        reserve = guide["extension_remaining_mm"]
        guide_end = guide["guide_offsets_mm"][1]
        sheet.notes.append(f"伸出侧缸余量 {reserve:g} mm，轨端余量 {guide_end:g} mm，止挡另核。")
    if static:
        sheet.notes.append("静态对照件仅表示外形，原装配引用和材质另核。")
    plan = dict(static_supports=static, assembly=asm.model_dump(mode="json"), drawing=sheet.model_dump(mode="json"),
                files=files, readback=None, production_release=False, status="hold")
    if q.readback:
        plan["readback"] = _review(plan, q, refs, load, records, rings["joint"]["measured"])
    return plan
