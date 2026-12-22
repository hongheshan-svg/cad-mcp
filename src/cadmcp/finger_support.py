"""Quasi-static wedge screening and an opposing two-pad transfer fixture."""
import base64
import hashlib
import math
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir import DrawingSpec, PartSpec
from .ir.assembly_resolve import invert_rigid, matmul, translate
from .ir.common import Strict
from .ir.resolve import resolve_part
from .learn.step_pair import _bounds, _common, _cross, _mounted, _require_solid, _volume
from .learn.tripod import _backed, _radius
from .rules import check_part, summarize
from .slot_layout import Allowance, Length


class AxialCase(Strict):
    phase: Literal["clamped", "stopping", "holding"]
    basis: Label
    away_N: Allowance = Field(description="沿离开挡面方向的设计外力上界，已计入工况与安全系数")
    low_N: Allowance = Field(description="每指沿闭合轴实际分力下界，失气无保持证据时取零")
    high_N: Allowance = Field(description="每指沿闭合轴实际分力上界")
    friction_min: float = Field(strict=True, ge=0, le=2, allow_inf_nan=False)

    @model_validator(mode="after")
    def ordered(self):
        if self.low_N > self.high_N:
            raise ValueError("reversed closing force range")
        return self


class TransferRest(Strict):
    basis: Label
    part_no: Label
    revision: Label
    material: Label
    surface_treatment: Label
    pitches_mm: list[Length] = Field(min_length=1, max_length=12, description="按成本、制造及安装优先级提供凸台中心距")
    pad_diameter_mm: Length
    pad_height_mm: Length
    thickness_mm: Length
    mount_pitch_mm: Length
    bore_mm: Length
    mount_radius_mm: Length = Field(description="安装孔含头部、安装工具的径向预留")
    web_mm: Length
    radial_error_mm: Length = Field(description="支点、外形及定位的总径向误差与边缘余量")
    backing_mm: Length
    clearance_mm: Length = Field(description="含运动及制造偏差的最小无干涉间距")

    @model_validator(mode="after")
    def layout(self):
        if self.mount_radius_mm < self.bore_mm/2 or len(set(self.pitches_mm)) != len(self.pitches_mm):
            raise ValueError("check the mounting radius and unique pitches")
        return self


def _dot(a, b):
    return sum(x*y for x, y in zip(a, b, strict=True))


def screen_axial(rows, axis, thrust, cases):
    """Incipient motion away from a unilateral stop. No out-of-plane friction credit."""
    out = dict(status="unresolved", retention_verified=False, selection_credit=False, cases={})
    if thrust["direction"] == "undetermined":
        return out
    stop = thrust["stop_direction"]
    slopes = []
    for row in rows:
        n = next(p["product_normal"] for p in row["contact"]["patches"] if p["role"] == "grip")
        c, s = _dot(n, axis), _dot(n, stop)
        if abs(c) < .5 or math.dist(n, [c*a+s*b for a, b in zip(axis, stop)]) > 1e-7:
            return out
        slopes.append(-s/abs(c))
    if len(slopes) != 2 or abs(slopes[0]-slopes[1]) > 1e-7:
        return out
    k = min(slopes)
    if abs(k) < 1e-10:
        k = 0.
    out.update(status="axial_trial_only", slope=k, neutral_friction=max(0., -k),
               untested_phases=sorted({"clamped", "stopping", "holding"}-{r.phase for r in cases.values()}))
    for name, case in cases.items():
        mu = case.friction_min
        # Resolve the normal plus limiting tangent on the closing and stop axes.
        # If the grip back-drives the product, the larger closing force is adverse.
        if 1-mu*k <= 1e-8:
            out["cases"][name] = dict(status="outside_wedge_model")
            continue
        ratio = (k+mu)/(1-mu*k)
        sustained = 2*ratio*(case.low_N if ratio >= 0 else case.high_N)
        deficit = max(0., case.away_N-sustained)
        frictionless = max(0., case.away_N-2*k*(case.low_N if k >= 0 else case.high_N))
        need = case.away_N/(2*ratio) if ratio > 1e-10 else None
        out["cases"][name] = dict(phase=case.phase, toward_stop_per_jaw_N_per_N=ratio,
            minimum_per_jaw_N=need, unassisted_margin_N=sustained-case.away_N,
            axial_deficit_N=deficit, deficit_without_friction_N=frictionless,
            status="support_required" if deficit > 0 else "limit_only" if sustained == case.away_N else "axial_margin")
    return out


def _frame(rows, axis, stop):
    # Use the grip patches even when the product extends far beyond the jaw centre.
    centers = []
    for row in rows:
        patches = [p for p in row["contact"]["patches"] if p["role"] == "grip"]
        area = sum(p["area_mm2"] for p in patches)
        centers.append([sum(p["center_mm"][i]*p["area_mm2"] for p in patches)/area for i in range(3)])
    origin = [(a+b)/2 for a, b in zip(*centers)]
    x = _cross(axis, stop)
    y = _cross(stop, x)
    return [list(row) for row in zip(x, y, stop, origin)] + [[0., 0., 0., 1.]]


def _cylinder(x, z, radius, h):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    return BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(x, 0, z), gp_Dir(0, 0, 1)), radius, h).Shape()


def _lands(product, cfg):
    from OCP.TopAbs import TopAbs_EDGE
    from OCP.TopoDS import TopoDS
    from .finger_imprint import _planes
    from .jaw_fit import _each
    from .learn.step_wall_distance import _compound

    # Flip local Z for the backing probe, preserving a right-handed frame.
    turned = _mounted(product, [[1, 0, 0, 0], [0, -1, 0, 0], [0, 0, -1, 0]])
    zmin = _bounds(product)[0][2]
    levels = {}
    for face, normal, point, _ in _planes(turned):
        if math.dist(normal, [0, 0, 1]) > 1e-8:
            continue
        edges = [TopoDS.Edge(s) for s in _each(face, TopAbs_EDGE)]
        if edges:
            levels.setdefault(round(point[2], 7), []).append((face, _compound(edges), point[2]))
    if len(levels) > 128:
        raise ValueError("too many support levels")
    results = []
    for pitch in cfg.pitches_mm:
        r = cfg.pad_diameter_mm/2
        if min(pitch-2*r, (cfg.mount_pitch_mm-pitch)/2-r-cfg.mount_radius_mm) < cfg.web_mm:
            results.append(dict(pitch_mm=pitch, issues=["tool_or_web"]))
            continue
        required = r+cfg.radial_error_mm
        for _, faces in sorted(levels.items(), reverse=True):
            z = faces[0][2]
            sites = (-pitch/2, pitch/2)
            margins = [_radius(faces, x, 0)-required for x in sites]
            if min(margins) < 0:
                continue
            issues = []
            gap = cfg.pad_height_mm+zmin+z
            if gap < cfg.clearance_mm:
                issues.append("base_too_close")
            if not all(_backed(turned, x, 0., z, required, cfg.backing_mm) for x in sites):
                issues.append("insufficient_backing")
            if any(_common(product, _cylinder(x, -z-cfg.pad_height_mm, required, cfg.pad_height_mm))
                   for x in sites):
                issues.append("approach_obstructed")
            results.append(dict(pitch_mm=pitch, face_z_mm=-z, edge_reserve_mm=margins,
                                base_clearance_mm=gap, issues=issues))
            break
        else:
            results.append(dict(pitch_mm=pitch, issues=["no_common_landing"]))
    return results


def _build(cfg, pitch):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.gp import gp_Pnt
    from .jaw_fit import _each

    width = max(cfg.pad_diameter_mm, 2*cfg.mount_radius_mm)+2*cfg.web_mm
    length = cfg.mount_pitch_mm+2*(cfg.mount_radius_mm+cfg.web_mm)
    t = cfg.thickness_mm
    dims = dict(Length=length, Width=width, BaseT=t, PadH=cfg.pad_height_mm, PadD=cfg.pad_diameter_mm,
                Pitch=pitch, Bore=cfg.bore_mm, MountPitch=cfg.mount_pitch_mm)
    features = [dict(feature="hole", face="top", type="simple", name="Mount", size="Bore",
                     pattern=dict(kind="grid", origin=["-MountPitch/2", 0], nx=2, ny=1, dx="MountPitch", dy=0))]
    features += [dict(feature="boss", name=name, face="top", height="PadH",
                      profile=dict(shape="circle", diameter="PadD", center=[pos, 0]))
                 for name, pos in (("Pad1", "-Pitch/2"), ("Pad2", "Pitch/2"))]
    part = PartSpec(name="TransferRest", part_no=cfg.part_no, title="双点随动承托试板",
                    material=cfg.material, surface_treatment=cfg.surface_treatment, parameters=dims,
                    base=dict(type="extrude", thickness="BaseT", profile=dict(shape="rect", width="Length",
                                                                               height="Width")), features=features)
    rules = summarize(check_part(resolve_part(part)))
    scale = 2 if length <= 70 and width <= 25 and t+cfg.pad_height_mm <= 25 else "auto"
    drawing = DrawingSpec(model=part.name, sheet="A3", sections="none", scale=scale,
                          views=[dict(type=v) for v in ("front", "top")],
                          title_block=dict(Project=cfg.part_no, revision=cfg.revision, designer="AI"),
                          notes=["仅用于随动承托试验，禁止投产。", "安装、脱离顺序与失气保持须另核。"]).for_ai()
    base = BRepPrimAPI_MakeBox(gp_Pnt(-length/2, -width/2, 0), length, width, t).Shape()
    pieces = [base]
    solid = base
    for sign in (-1, 1):
        hole = _cylinder(sign*cfg.mount_pitch_mm/2, -1, cfg.bore_mm/2, t+2)
        solid = BRepAlgoAPI_Cut(solid, hole).Shape()
        pad = _cylinder(sign*pitch/2, t, cfg.pad_diameter_mm/2, cfg.pad_height_mm)
        pieces.append(pad)
        solid = BRepAlgoAPI_Fuse(solid, pad).Shape()
    obj, = list(_each(solid, TopAbs_SOLID))
    expected = length*width*t+math.pi/2*(cfg.pad_diameter_mm**2*cfg.pad_height_mm-cfg.bore_mm**2*t)
    if abs(_volume(_require_solid(obj))-expected) > 1e-6:
        raise ValueError("support volume mismatch")
    return obj, pieces, rules, dict(part=part.model_dump(mode="json"), drawing=drawing.planning_payload())


def _swept(box, start, end):
    return ([x+min(a, b) for x, a, b in zip(box[:3], start, end)],
            [x+max(a, b) for x, a, b in zip(box[3:], start, end)])


def _motion(pieces, frame, obstacles, stages, product_group):
    """One assembly axis must separate each pair of independent swept boxes."""
    shapes = [sum(_bounds(_mounted(piece, frame[:3])), ()) for piece in pieces]
    zero = [0.]*3
    best = {}
    prior = {g: zero for g in next(iter(stages.values()))}
    for stage_index, (name, end) in enumerate(stages.items()):
        local = [_swept(box, prior[product_group], end[product_group]) for box in shapes]
        worst = None
        for path, index, bounds, group, initial in obstacles:
            begin = [a+b for a, b in zip(prior[group], initial if not stage_index else zero)]
            lo, hi = _swept(bounds, begin, end[group])
            for piece, (a, b) in enumerate(local):
                gap = max(max(x-v, u-y) for x, y, u, v in zip(lo, hi, a, b))
                if worst is None or gap < worst["lower_mm"]:
                    worst = dict(lower_mm=gap, member=path, body_index=index, piece=piece)
        best[name] = worst
        prior = end
    return best


def receiver(cfg, rows, axis, thrust, product, stages, product_group, obstacles, emit):
    from .finger_imprint import _contacts, _planes, _reopen

    out = dict(issues=[], production_release=False, motion_authorized=False, retention_verified=False,
               obstacle_bodies=len(obstacles), strategy="translate_with_product",
               unresolved=["carrier_and_fasteners", "support_before_opening", "contact_pressure",
                           "stop_reaction_and_moments", "independent_support_after_loss"])
    if thrust["direction"] == "undetermined":
        return dict(out, issues=["ambiguous_stop_or_grip"])
    stop = thrust["stop_direction"]
    root = _frame(rows, axis, stop)
    local = _mounted(product, invert_rigid(root)[:3])
    out["layouts"] = layouts = _lands(local, cfg)
    for layout in layouts:
        if layout["issues"]:
            continue
        z = layout["face_z_mm"]-cfg.thickness_mm-cfg.pad_height_mm
        frame = matmul(root, translate(0., 0., z))
        solid, pieces, rules, job = _build(cfg, layout["pitch_mm"])
        layout["rules"] = rules
        if not rules["passed"]:
            layout["issues"].append("part_rules")
            continue
        path = _motion(pieces, frame, obstacles, stages, product_group)
        layout["sweep"] = path
        if any(v["lower_mm"] < cfg.clearance_mm for v in path.values()):
            layout["issues"].append("surrounding_clearance_not_proven")
            continue
        reopened, data, error = _reopen(solid)
        mounted = _mounted(reopened, frame[:3])
        contact = _contacts(mounted, list(_planes(product)), [-x for x in stop], 1e-5)
        expected = math.pi*cfg.pad_diameter_mm**2/4
        pads = [r for r in contact["patches"] if r["role"] == "grip"]
        if (_common(mounted, product) or len(pads) != 2 or len(contact["patches"]) != 2
                or any(abs(r["area_mm2"]-expected) > 1e-6 for r in pads)):
            layout["issues"].append("contact_not_verified")
            continue
        fixed = {}
        for name, end in stages.items():
            xyz = end[product_group]
            fixed[name] = _common(mounted, _mounted(product, translate(*xyz)[:3])) if any(xyz) else 0.
        pose = dict(assembly_from_rest_mm=frame, step_volume_error_mm3=error,
                    fixed_rest_overlap_mm3=fixed, fixed_rest_interference=any(fixed.values()))
        layout.update(pad_contacts=pads, **pose)
        if "job" in out:
            continue
        out.update(job=job, selected_pitch_mm=layout["pitch_mm"], step_sha256=hashlib.sha256(data).hexdigest(), **pose)
        if emit:
            out["step_base64"] = base64.b64encode(data).decode("ascii")
    if "job" not in out:
        out["issues"].append("no_verified_layout")
    return out


def common_pitch(cfg, variants):
    """Maximise the smallest residual across every variant after the mandatory reserves."""
    choices = []
    for pitch in cfg.pitches_mm:
        failures, reserves = {}, {}
        for name, trial in variants.items():
            rest = trial.get("receiver", {})
            row = next((r for r in rest.get("layouts", []) if r["pitch_mm"] == pitch), None)
            if trial["issues"] or not row or row["issues"] or "pad_contacts" not in row:
                failures[name] = trial["issues"] or (row["issues"] if row else rest.get("issues")) or ["unverified"]
                continue
            reserves[name] = min(*row["edge_reserve_mm"], row["base_clearance_mm"]-cfg.clearance_mm,
                                 *(r["lower_mm"]-cfg.clearance_mm for r in row["sweep"].values()))
        choices.append(dict(pitch_mm=pitch, failures=failures, reserves_mm=reserves,
                            worst_reserve_mm=None if failures else min(reserves.values())))
    best = max((r for r in choices if not r["failures"]),
               key=lambda r: math.floor(r["worst_reserve_mm"]*1000), default=None)
    return choices, best


def compare_rests(options, reports):
    from .finger_imprint import _reopen

    cfg = options.receiver
    trials = {name: r["trials"][0] for name, r in reports.items()}
    choices, best = common_pitch(cfg, trials)
    evidence = {}
    for name, trial in trials.items():
        report = reports[name]
        rest = trial.get("receiver", {})
        evidence[name] = dict(assembly_sha256=report["assembly_sha256"], structure_sha256=report["structure_sha256"],
                              configuration=report["configuration"], issues=trial["issues"],
                              axial=trial.get("axial"), flags=trial.get("review_flags", []),
                              obstacle_bodies=rest.get("obstacle_bodies"), layouts=rest.get("layouts", []))
    out = dict(variants=evidence, choices=choices, options=options.model_dump(mode="json"),
               status="review_required", production_release=False, motion_authorized=False, purchase_authorized=False,
               retention_verified=False, unresolved=["mounting_and_carrier", "loss_of_air", "load_and_moment",
                                                     "product_contact_pressure", "handoff_and_support_timing"])
    if not best:
        return dict(out, issues=["no_common_geometry"])
    pitch = best["pitch_mm"]
    obj, _, rules, job = _build(cfg, pitch)
    if not rules["passed"]:
        return dict(out, issues=["part_rules"], rules=rules)
    _, data, error = _reopen(obj)
    out.update(issues=[], job=job, selected_pitch_mm=pitch, rules=rules, step_volume_error_mm3=error,
               step_sha256=hashlib.sha256(data).hexdigest())
    if options.export_mm is not None:
        out["step_base64"] = base64.b64encode(data).decode("ascii")
    return out
