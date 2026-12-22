"""Derive removable jaw-tip profiles from a placed product, in the original finger frames."""
import base64
import hashlib
import io
from itertools import combinations
import math
from types import SimpleNamespace

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .finger_support import AxialCase, TransferRest, receiver, screen_axial
from .fixed_handoff import FixedHandoff, check_fixed_handoff
from .ir.assembly_resolve import invert_rigid, matmul, translate
from .ir.common import Strict
from .jaw_contact import _difference
from .jaw_fit import EPS, _audit, _each, _interface
from .learn.cycle_solids import _measure
from .learn.step_pair import _bounds, _mounted, _overlap, _read, _require_solid, _volume
from .slot_layout import Length


class FingerImprint(Strict):
    basis: Label
    closures_mm: list[Length] = Field(min_length=1, max_length=4,
        description="从已就位起点两指各自向内的仿形试算量，不是实物压缩量")
    tip_keepout_mm: Length = Field(description="切除区到滑块最前端沿气爪局部 X 要保留的最小距离")
    max_angle_deg: float = Field(strict=True, ge=0, le=45, description="计入夹持投影的产品面法线与开合轴最大夹角")
    minimum_projected_mm2: Length | None = None
    axial_cases: dict[Label, AxialCase] = Field(default_factory=dict, max_length=16,
        description="沿挡面法线的单向离座试算，不能代替失气全时段和偏载验证")
    receiver: TransferRest | None = Field(default=None, description="按装配包络试排与产品一起平移的双凸台承托板")
    fixed_handoff: FixedHandoff | None = Field(default=None, description="产品与承托静止，按每段同步直线运动复核取料头退回")
    export_mm: Length | None = Field(default=None, description="按所列一档返回两指 STEP，省略时只返回度量")

    @model_validator(mode="after")
    def distinct(self):
        if len(set(self.closures_mm)) != len(self.closures_mm):
            raise ValueError("choose distinct profiling depths")
        if self.export_mm is not None and self.export_mm not in self.closures_mm:
            raise ValueError("export one of the requested depths")
        if self.fixed_handoff and (len(self.closures_mm) != 1 or not self.receiver or len(self.receiver.pitches_mm) != 1):
            raise ValueError("choose one profiling depth and one receiver pitch for a fixed handoff")
        return self


def _dot(a, b):
    return sum(x*y for x, y in zip(a, b, strict=True))


def _planes(shape):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from OCP.TopoDS import TopoDS

    for item in _each(shape, TopAbs_FACE):
        face = TopoDS.Face(item)
        surf = BRepAdaptor_Surface(face)
        if surf.GetType() == GeomAbs_Plane:
            plane = surf.Plane()
            normal = plane.Axis().Direction().Coord()
            if face.Orientation() == TopAbs_REVERSED:
                normal = tuple(-v for v in normal)
            yield face, normal, plane.Location().Coord(), _bounds(face)


def _contacts(finger, product_planes, outward, angle):
    """Only credit coplanar patches with opposite outward normals. Disregard edge contact."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    patches = []
    projected = transverse = other = 0.
    count = 0
    for face, n, origin, (lo, hi) in _planes(finger):
        for target, normal, point, (a, b) in product_planes:
            if any(x > v+EPS or u > y+EPS for x, y, u, v in zip(lo, hi, a, b)):
                continue
            if math.dist(n, [-v for v in normal]) > 1e-8 or abs(_dot(n, origin)-_dot(n, point)) > EPS:
                continue
            count += 1
            if count > 256:
                raise ValueError("too many candidate contact faces")
            op = BRepAlgoAPI_Common(face, target)
            if not op.IsDone() or op.Shape().IsNull() or not BRepCheck_Analyzer(op.Shape()).IsValid():
                raise ValueError("cannot establish contact patch")
            props = GProp_GProps()
            BRepGProp.SurfaceProperties_s(op.Shape(), props)
            area = props.Mass()
            if not math.isfinite(area) or area < 0:
                raise ValueError("invalid common area")
            if area <= EPS:
                continue
            cosine = max(-1., min(1., _dot(normal, outward)))
            tilt = math.degrees(math.atan2(math.dist(normal, [cosine*x for x in outward]), cosine))
            if abs(cosine) <= 1e-8:
                role = "transverse"
                transverse += area
            elif tilt <= angle+1e-8:
                role = "grip"
                projected += area*cosine
            else:
                role = "other"
                other += area
            patches.append(dict(role=role, area_mm2=area, angle_deg=tilt, product_normal=list(normal),
                                center_mm=list(props.CentreOfMass().Coord())))
    return dict(projected_mm2=projected, transverse_mm2=transverse, other_mm2=other, patches=patches)


def _side_thrust(rows, axis):
    """Normal-force geometry alone, before friction or a unilateral stop reaction."""
    def common_direction(normals):
        if normals and all(math.dist(v, normals[0]) < 1e-8 for v in normals):
            return normals[0]

    result = dict(direction="undetermined", model="unit_closing_component_per_jaw_frictionless",
                  retention_verified=False)
    faces = [r["contact"]["patches"] for r in rows]
    if any(r["modified_curved_faces"] or r["contact"]["other_mm2"] for r in rows):
        return result
    normals = [common_direction([p["product_normal"] for p in side if p["role"] == "grip"])
               for side in faces]
    if any(n is None for n in normals):
        return result
    # Forces on the product point opposite to the product's outward normals.
    forces = [[-v/abs(_dot(n, axis)) for v in n] for n in normals]
    net = [a+b for a, b in zip(*forces)]
    result.update(product_force_per_unit=net)
    stop = common_direction([p["product_normal"] for side in faces for p in side if p["role"] == "transverse"])
    if stop is not None:
        value = _dot(net, stop)
        direction = "neutral" if abs(value) < 1e-8 else "toward_stop" if value > 0 else "away_from_stop"
        result.update(direction=direction, stop_direction=stop, toward_stop_per_unit=value)
    return result


def _trim(finger, product):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_SOLID
    from OCP.TopoDS import TopoDS

    cut = BRepAlgoAPI_Cut(finger, product)
    if not cut.IsDone() or cut.Shape().IsNull():
        raise ValueError("finger profiling failed")
    pieces = list(_each(cut.Shape(), TopAbs_SOLID))
    if len(pieces) != 1:
        raise ValueError("profile must leave one connected finger")
    curved = 0
    for face in _each(product, TopAbs_FACE):
        if BRepAdaptor_Surface(TopoDS.Face(face)).GetType() != GeomAbs_Plane:
            curved += cut.Modified(face).Size()
    return _require_solid(pieces[0]), curved


def _reopen(solid):
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    writer, stream = STEPControl_Writer(), io.BytesIO()
    if writer.Transfer(solid, STEPControl_AsIs) != IFSelect_RetDone or writer.WriteStream(stream) != IFSelect_RetDone:
        raise ValueError("cannot export profiled finger")
    data = stream.getvalue()
    if len(data) > 2 << 20:
        raise ValueError("finger STEP exceeds 2 MiB")
    reopened = _read(data)
    error = _difference(solid, reopened)
    if error > EPS:
        raise ValueError("profile changed on STEP readback")
    return reopened, data, error


def _shift(solid, delta):
    return _mounted(solid, translate(*delta)[:3])


def _candidate(options, spec, paths, owners, matrices, installed, stages, drive, signs, tip, seat,
               planes, axis, closure, capture):
    offset = seat["slider_offset_mm"]-closure
    if offset <= EPS or closure > spec.close_probe_mm:
        return dict(issues=["outside_verified_probe_range"])
    inverse = invert_rigid(matrices[spec.drive])
    moved = [_shift(s, (0., signs.get(i, 0)*offset, 0.)) for i, s in enumerate(drive)]
    product = installed[spec.product][0]
    fingers, rows, issues, files = [], [], [], {}
    for path, sign in zip(paths, (-1, 1), strict=True):
        outward = [v*sign for v in axis]
        delta = [-closure*v for v in outward]
        frame = matmul(translate(*delta), matrices[path])
        blank = _shift(installed[path][0], delta)
        removed, region = _overlap(blank, product)
        if removed <= EPS:
            return dict(issues=["no_measurable_cut"], path=path)
        separation = tip-_bounds(_mounted(region, inverse[:3]))[1][0]
        if separation < options.tip_keepout_mm:
            return dict(issues=["cut_enters_protected_zone"], path=path, tip_margin_mm=separation)
        cut, curved = _trim(blank, product)
        if abs(_volume(blank)-_volume(cut)-removed) > EPS:
            raise ValueError("inconsistent material removal")
        local = _mounted(cut, invert_rigid(frame)[:3])
        rebuilt, data, error = _reopen(local)
        actual = _mounted(rebuilt, frame[:3])
        contact = _contacts(actual, planes, outward, options.max_angle_deg)
        if contact["projected_mm2"] <= EPS:
            issues.append("no_projected_flat_contact")
        elif options.minimum_projected_mm2 and contact["projected_mm2"] < options.minimum_projected_mm2:
            issues.append("projected_area_shortfall")
        ends = {}
        for name, end in stages.items():
            # The new contact pose is deeper. Preserve the specified absolute stage endpoints.
            shifts = [[v-d for v, d in zip(end[owners[path]], delta)], end[owners[spec.product]]]
            hit = _measure([actual], [product], shifts)
            if hit["conflicts"] or hit["largest_body_overlap_mm3"]:
                issues.append("stage_product_interference_or_conflict")
            ends[name] = dict(distance_mm=hit["distance_mm"], overlap_mm3=hit["largest_body_overlap_mm3"],
                              finger_from_imprint_mm=shifts[0])
        fingers.append(actual)
        rows.append(dict(path=path, assembly_from_finger_mm=frame,
                         product_in_finger_mm=matmul(invert_rigid(frame), matrices[spec.product]),
                         removed_mm3=removed, tip_margin_mm=separation, modified_curved_faces=curved,
                         contact=contact, ends=ends, step_volume_error_mm3=error,
                         step_sha256=hashlib.sha256(data).hexdigest()))
        if options.export_mm == closure:
            files[path] = base64.b64encode(data).decode("ascii")
    req = SimpleNamespace(clearance_mm=spec.clearance_mm, support_mm2=spec.support_mm2 or EPS)
    fit = _audit(req, moved, _interface(moved, spec.mouth_mm)[0], [_mounted(f, inverse[:3]) for f in fingers])
    if not fit["seated"] or any(abs(a["shared_face_mm2"]-b["shared_face_mm2"]) > EPS
                                for a, b in zip(fit["sides"], seat["trial"]["sides"])):
        issues.append("mount_changed")
    parts = [product, *fingers, *[_mounted(s, matrices[spec.drive][:3]) for s in moved]]
    capture.extend(parts)
    pairs = []
    for i, j in combinations(range(6), 2):
        hit = _measure([parts[i]], [parts[j]], [[0.]*3]*2)
        if hit["conflicts"] or hit["largest_body_overlap_mm3"]:
            issues.append("imprint_interference_or_conflict")
        pairs.append(dict(indices=[i, j], distance_mm=hit["distance_mm"], overlap_mm3=hit["largest_body_overlap_mm3"]))
    thrust = _side_thrust(rows, axis)
    risks = {"away_from_stop": ["unseating_tendency"], "toward_stop": ["stop_reaction_required"],
             "neutral": [], "undetermined": ["lateral_force_unverified"]}[thrust["direction"]]
    if any(r["modified_curved_faces"] for r in rows):
        risks.append("curved_profile_tool_access")
    result = dict(issues=sorted(set(issues)), fingers=rows, mounting=fit, pairs=pairs,
                  side_thrust=thrust, review_flags=risks, production_release=False,
                  drive_moves_y_mm=[signs.get(i, 0)*offset for i in range(3)],
                  minimum_projected_mm2=min(r["contact"]["projected_mm2"] for r in rows))
    if files and not issues:
        result["step_base64"] = files
    return result


def compare_imprints(options, spec, paths, owners, matrices, installed, stages, drive, signs, tip, seat, stroke,
                     obstacles, scene, load):
    if len(stages) > 8:
        raise ValueError("choose at most eight stage endpoints per profile comparison")
    axis = [row[1] for row in matrices[spec.drive][:3]]
    planes = list(_planes(installed[spec.product][0]))
    baseline = [dict(path=k, contact=_contacts(installed[k][0], planes, [sign*v for v in axis], options.max_angle_deg))
                for k, sign in zip(paths, (-1, 1))]
    results = []
    for closure in sorted(options.closures_mm):
        parts = []
        try:
            candidate = _candidate(options, spec, paths, owners, matrices, installed, stages, drive, signs, tip, seat,
                                   planes, axis, closure, parts)
        except (ValueError, RuntimeError) as exc:
            candidate = dict(issues=["geometry_unverified"], reason=str(exc))
        if not candidate["issues"] and (options.axial_cases or options.receiver):
            rows, thrust = candidate["fingers"], candidate["side_thrust"]
            candidate["axial"] = screen_axial(rows, axis, thrust, options.axial_cases)
            if options.receiver:
                # Use the saved envelopes (a superset of the trimmed fingers). Seat the
                # sliders at every stage, then close both moving groups at the start only.
                sides = {owners[k]: sign for sign, k in zip((-1, 1), paths)}
                starts = []
                for k, i, box, group in obstacles:
                    sign = sides.get(group, 0)
                    initial = [-sign*closure*v for v in axis]
                    if k == spec.drive:
                        shift = seat["slider_offset_mm"]
                        box = [x+sign*shift*axis[j % 3] for j, x in enumerate(box)]
                    starts.append((k, i, box, group, initial))
                try:
                    candidate["receiver"] = receiver(options.receiver, rows, axis, thrust, installed[spec.product][0],
                                                     stages, owners[spec.product], starts,
                                                     options.export_mm == closure or bool(options.fixed_handoff))
                except (ValueError, RuntimeError) as exc:
                    candidate["receiver"] = dict(issues=["rest_unverified"], reason=str(exc), production_release=False)
                candidate["review_flags"].extend(candidate["receiver"]["issues"])
                if options.fixed_handoff and not candidate["receiver"]["issues"]:
                    rest = candidate["receiver"]
                    solid = _read(base64.b64decode(rest["step_base64"], validate=True))
                    if options.export_mm is None:
                        rest.pop("step_base64")
                    parts.append(_mounted(solid, rest["assembly_from_rest_mm"][:3]))
                    study = check_fixed_handoff(options.fixed_handoff, spec, owners, stages, candidate,
                                                signs, parts, obstacles, options.receiver.clearance_mm, scene, load)
                    candidate["fixed_handoff"] = study
                    candidate["review_flags"].extend(study["issues"])
        results.append(dict(closure_mm=closure, **candidate))
    return dict(options=options.model_dump(mode="json"), baseline=baseline, trials=results,
                member_order=[spec.product, *paths, *[f"{spec.drive}#STEP{i}" for i in range(1, 4)]],
                stroke=stroke, seating=seat, status="review_required", production_release=False,
                motion_authorized=False, purchase_authorized=False, source_modified=False,
                unresolved=["tip_wall_and_tool_access", "manufacturing_and_position_tolerance",
                            "surface_pressure_and_retention", "travel_limits", "continuous_motion",
                            "other_assembly_members", "loss_of_air"] +
                           (["required_projected_area"] if not options.minimum_projected_mm2 else []))
