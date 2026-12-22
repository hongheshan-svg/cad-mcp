"""Check the removable plate alone. The workpiece is never part of this load path."""
import math
from itertools import product

from pydantic import Field, model_validator

from .drawing_delivery import Digest, Label
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .learn.orientation_ports import Allowance
from .learn.rest_clamp import VerticalCase, reaction_lines, restrict_force
from .learn.step_pair import _common, _mounted, _volume
from .learn.tripod import Coordinate, Distance, _centroid, _top
from .rules import check_part, summarize


class BridgeOption(Strict):
    part_no: Label
    half_span_mm: Distance
    offset_y_mm: Coordinate
    tip_diameter_mm: Distance
    tip_height_mm: Distance
    thickness_mm: Distance
    stock_edge_mm: Distance
    max_tip_share: float = Field(strict=True, ge=.5, lt=1, allow_inf_nan=False)
    force_n: tuple[Distance, Distance] = Field(description="两端合计有效力范围，含压头自重，不含判向板自重")
    cost: float | None = Field(None, strict=True, ge=0, allow_inf_nan=False, description="同一计价口径的安装总成本")

    @model_validator(mode="after")
    def ordered(self):
        if self.force_n[0] > self.force_n[1] or 2*self.half_span_mm <= self.tip_diameter_mm:
            raise ValueError("invalid force range or overlapping contact tips")
        return self


class BridgeExport(Strict):
    part_no: Label
    file: Label
    sha256: Digest


class PlateLoad(VerticalCase):
    """External load on the plate, excluding both the plate weight and bridge force."""


class ProbeSeating(Strict):
    basis: Label
    gravity_m_s2: Distance
    reaction_shift_xy_mm: tuple[Allowance, Allowance] = Field(
        description="各脚竖向反力作用点相对名义中心的独立 X、Y 偏差上界")
    minimum_reaction_n: Distance
    pad_mean_limit_mpa: Distance
    cases: list[PlateLoad] = Field(min_length=1, max_length=16,
        description="板心下方支承面原点，装配绕 Z 旋转前的局部轴，外载不含板重和压头")
    material: Label
    surface_treatment: Label | None = None
    revision: Label
    access_gap_mm: Distance
    head_error_mm: Allowance
    tip_mean_limit_mpa: Distance
    candidates: list[BridgeOption] = Field(default_factory=list, max_length=16)
    built: BridgeExport | None = None

    @model_validator(mode="after")
    def unique(self):
        for labels in ([c.name for c in self.cases], [b.part_no for b in self.candidates]):
            if len(set(n.casefold() for n in labels)) != len(labels):
                raise ValueError("distinct load cases and distinct bridge numbers required")
        return self


def _triangles(points, errors):
    # Each determinant is affine in each individual coordinate. With fixed
    # denominator sign, extreme reactions for any fixed load occur at corners.
    dx, dy = errors
    shifts = sorted(set(product((-dx, dx), (-dy, dy))))
    triangles = []
    sign = None
    for offsets in product(shifts, repeat=3):
        pads = [[x+u, y+v] for (x, y), (u, v) in zip(points, offsets, strict=True)]
        (x, y), (u, v), (s, t) = pads
        det = (u-x)*(t-y)-(v-y)*(s-x)
        if abs(det) < 1e-9 or (sign is not None and sign != (det > 0)):
            return []
        sign = det > 0
        triangles.append(pads)
    return triangles


def _screen(triangles, cases, req, diameter, head=None):
    pad_limit = math.pi*(diameter/2)**2*req.pad_mean_limit_mpa
    start, end = head.force_n if head else (0., 0.)
    tip_limit = math.pi*(head.tip_diameter_mm/2)**2*req.tip_mean_limit_mpa/head.max_tip_share if head else 0.
    args = (head.half_span_mm, head.offset_y_mm, head.max_tip_share, req.head_error_mm) if head else (0, 0, .5, 0)
    bounds = (0., tip_limit)
    lower = upper = None
    failures = set()
    if end > tip_limit:
        failures.add("tip_pressure")
    for pads in triangles:
        for i, name, initial, slopes in reaction_lines(pads, cases, *args):
            if bounds is not None:
                bounds = restrict_force(*bounds, initial, slopes, req.minimum_reaction_n, pad_limit)
            for force in (start, end):
                lo, hi = (initial+s*force for s in slopes)
                if lower is None or lo < lower["reaction_n"]:
                    lower = dict(case=name, foot=i, force_n=force, reaction_n=lo, pad_xy_mm=pads)
                if upper is None or hi > upper["reaction_n"]:
                    upper = dict(case=name, foot=i, force_n=force, reaction_n=hi, pad_xy_mm=pads)
    if lower["reaction_n"] < req.minimum_reaction_n:
        failures.add("foot_unloaded" if lower["reaction_n"] <= 0 else "reaction_margin")
    if upper["reaction_n"] > pad_limit:
        failures.add("foot_pressure")
    if not bounds or start < bounds[0] or end > bounds[1]:
        failures.add("outside_force_window")
    return dict(issues=sorted(failures), force_window_n=bounds, minimum=lower, maximum=upper,
                foot_limit_n=pad_limit, total_tip_limit_n=tip_limit)


def _size(head):
    width = head.tip_diameter_mm+2*head.stock_edge_mm
    return 2*head.half_span_mm+width, width


def _bridge_solid(head):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from .learn.step_access import _cylinder

    a, b = _size(head)
    shape = BRepPrimAPI_MakeBox(gp_Pnt(-a/2, -b/2, 0), a, b, head.thickness_mm).Solid()
    for x in (-head.half_span_mm, head.half_span_mm):
        tip = _cylinder((x, 0, 0), (0, 0, 1), head.tip_diameter_mm/2, 0, head.thickness_mm+head.tip_height_mm)
        shape = BRepAlgoAPI_Fuse(shape, tip).Shape()
    return shape


def _job(project, req, head):
    a, b = _size(head)
    part = PartSpec(name="ProbeBridge", part_no=head.part_no, title="判向板双点试压头", material=req.material,
                    surface_treatment=req.surface_treatment,
                    parameters=dict(Length=a, Width=b, BaseT=head.thickness_mm, TipD=head.tip_diameter_mm,
                                    TipH=head.tip_height_mm, Span=2*head.half_span_mm),
                    base=dict(type="extrude", profile=dict(shape="rect", width="Length", height="Width"),
                              thickness="BaseT"),
                    features=[dict(feature="boss", name=f"Tip{i}", face="top", height="TipH",
                                   profile=dict(shape="circle", diameter="TipD", center=[x, 0]))
                              for i, x in enumerate(("-Span/2", "Span/2"), 1)])
    scale = 5 if max(a, b, head.thickness_mm+head.tip_height_mm) <= 30 else "auto"
    sheet = DrawingSpec(model=part.name, sheet="A3", scale=scale, sections="none",
                        views=[dict(type=v) for v in ("front", "top")],
                        title_block=dict(Project=project, revision=req.revision, designer="AI",
                                         Quantity="1", QuantityLayout="GBAboveDescription"),
                        notes=["双凸台朝下，仅接触判向板。", "载荷及安装待核，禁止投产。"]).for_ai()
    return dict(part=part.model_dump(mode="json"), drawing=sheet.planning_payload()), summarize(
        check_part(resolve_part(part)))


def plan_seating(project, q, tool, out, numbers, bridge_export):
    from .learn.product_guides import _pad_area
    from .learn.step_sections import _compare_solid

    req = q.seating
    issues = []
    study = out["seating"] = dict(issues=issues, status="hold", load_verified=False, production_release=False,
                                  paired_exports_checked=False,
                                  purchase_authorized=False, input=req.model_dump(mode="json", exclude={"built"}))
    if any(c.part_no.casefold() in {n.casefold() for n in [*numbers, q.part_no]} for c in req.candidates):
        raise ValueError("bridge part number already assigned")
    pads = [[x, -y] for x, y in out["leg_xy_mm"]]
    corners = _triangles(pads, req.reaction_shift_xy_mm)
    if not corners:
        issues.append("support_triangle")
        return
    # The plate is already flipped to feet down. Its local coordinates have
    # not yet been rotated into the row. Exclude unknown hardware and product.
    density = resolve_part(PartSpec(**out["job"]["part"])).density
    mass = _volume(tool)*density*1e-9
    weight = mass*req.gravity_m_s2
    x, y, _ = _centroid(tool)
    cases = [VerticalCase(name=c.name, downward_n=c.downward_n+weight,
                          mx_nmm=c.mx_nmm-y*weight, my_nmm=c.my_nmm+x*weight) for c in req.cases]
    study.update(center_xy_mm=[x, y], plate_mass_kg=mass, weight_n=weight, feet_xy_mm=pads,
                 support_combinations=len(corners), net_cases=[c.model_dump() for c in cases])
    bare = study["without_head"] = _screen(corners, cases, req, q.leg_diameter_mm)
    study["gravity_only"] = _screen(corners, [VerticalCase(name="gravity", downward_n=weight,
                                                        mx_nmm=-y*weight, my_nmm=x*weight)],
                                    req, q.leg_diameter_mm)
    if not bare["issues"]:
        study["reason"] = "no_head_required_for_cases"
        if req.built:
            issues.append("unexpected_bridge")
        return
    size = out["size_xy_mm"]
    bores = [((x, -y), d/2) for (x, y), d in zip(out["selected"]["port_xy_mm"], q.bore_diameters_mm,
                                                 strict=True)]
    alternatives = study["alternatives"] = []
    viable = []
    for head in req.candidates:
        a, b = _size(head)
        dy = head.offset_y_mm
        # The rectangular web bounds both tips. Keep the entire measurement
        # apertures clear over the vertical path, not just the nominal rays.
        port_gap = min(math.hypot(max(0., abs(x)-a/2), max(0., abs(y-dy)-b/2))-r
                       for (x, y), r in bores)-req.head_error_mm
        edge = min((size[0]-a)/2, (size[1]-b)/2-abs(dy))-req.head_error_mm
        checks = _screen(corners, cases, req, q.leg_diameter_mm, head)
        if port_gap < req.access_gap_mm:
            checks["issues"].append("port_access")
        if edge < req.access_gap_mm:
            checks["issues"].append("plate_edge")
        stock = a*b*(head.thickness_mm+head.tip_height_mm)
        alternatives.append(dict(part_no=head.part_no, cost=head.cost, stock_mm3=stock,
                                 port_gap_mm=port_gap, edge_gap_mm=edge, **checks))
        if not checks["issues"]:
            viable.append((head, stock, min(port_gap, edge)))
    if not viable:
        issues.append("no_feasible_bridge")
        return
    if len(viable) > 1 and any(h.cost is None for h, _, _ in viable):
        issues.append("incomplete_costs")
        return
    head, _, _ = min(viable, key=lambda v: (v[0].cost, v[1], -v[2], v[0].part_no))
    study.update(selected=head.part_no, selection_basis=["feasibility", "cost", "stock_volume", "access_gap"])
    ref = _bridge_solid(head)
    if req.built:
        if req.built.part_no != head.part_no or bridge_export is None:
            issues.append("bridge_identity")
            return
        study["export_check"] = _compare_solid(bridge_export, ref)
        if not study["export_check"]["matched"]:
            issues.append("bridge_export_check")
            return
        ref = bridge_export
        study["paired_exports_checked"] = out.get("export_check", {}).get("matched", False)
    faces, _, top = _top(tool)
    height = head.thickness_mm+head.tip_height_mm
    dy = head.offset_y_mm
    mounted = _mounted(ref, [[1, 0, 0, 0], [0, -1, 0, dy], [0, 0, -1, top+height]])
    areas = [_pad_area(faces, u, dy, top, head.tip_diameter_mm/2) for u in (-head.half_span_mm, head.half_span_mm)]
    study.update(tip_contacts_mm2=areas, overlap_mm3=_common(tool, mounted))
    if study["overlap_mm3"] or not all(math.isclose(a, math.pi*(head.tip_diameter_mm/2)**2,
                                                  rel_tol=1e-7) for a in areas):
        issues.append("bridge_contact")
        return
    job, study["checks"] = _job(project, req, head)
    if not study["checks"]["passed"]:
        issues.append("bridge_rules")
        return
    study.update(reason="bridge_trial", job=job, placements=[])
    for placement in out["placements"]:
        x, y, z = placement["offset_mm"]
        rotation = placement["rotate_xyz_deg"]
        offset = [x-dy, y, z+height] if rotation[2] else [x, y+dy, z+height]
        study["placements"].append(dict(station=placement["station"], rotate_xyz_deg=rotation, offset_mm=offset))
