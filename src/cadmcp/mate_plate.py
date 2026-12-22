"""Design a mating plate from a measured outer face, independently of its outline."""
import math
from decimal import Decimal, ROUND_CEILING
from itertools import combinations

from pydantic import Field, model_validator

from .drawing_delivery import Digest, Label
from .guide_screw_check import RouteExport
from .ir import AssemblySpec, DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .module_board import ModuleEnd
from .ring_plate import RingFile, RingRequest, _Loss, _Offer, _Size, plan_ring
from .rules import check_part, hole_edge_screen_mm, summarize
from .selection_order import Priorities, shortlist


class Passage(Strict):
    source_diameter_mm: _Size
    count: int = Field(strict=True, ge=1, le=36)
    envelope_mm: _Size = Field(description="Maximum diameter that must pass on the source axis")
    radial_clearance_mm: _Loss


class Blank(_Offer):
    thickness_mm: _Size
    thickness_error_mm: _Loss


class MateCapture(Strict):
    structure: Label
    structure_sha256: Digest
    assembly_sha256: Digest
    configuration: Label
    ring: RouteExport
    plate: RouteExport


class MateRequest(Strict):
    project: Label
    revision: Label
    part_no: Label
    material: Label
    basis: Label
    cost_basis: Label
    source: ModuleEnd
    passages: list[Passage] = Field(min_length=1, max_length=12)
    drill_increment_mm: _Size
    stock_increment_mm: _Size
    min_web_mm: _Size
    support_band_mm: _Size
    source_radius_error_mm: _Loss
    hole_radius_error_mm: _Loss
    position_error_mm: _Loss
    edge_error_mm: _Loss
    maximum_width_mm: _Size
    maximum_height_mm: _Size
    stack_min_mm: _Size
    stack_max_mm: _Size
    source_thickness_error_mm: _Loss
    options: dict[Label, Blank] = Field(min_length=1, max_length=64)
    built: RingFile | None = None
    ring: RingRequest | None = None
    assembly_no: Label | None = None
    capture: MateCapture | None = None

    @model_validator(mode="after")
    def consistent(self):
        sizes = [p.source_diameter_mm for p in self.passages]
        if (sum(p.count for p in self.passages) > 36 or sum(p.count for p in self.passages) < 2
                or any(abs(a-b) < 2e-6 for a, b in combinations(sizes, 2))):
            raise ValueError("require 2 to 36 holes grouped by distinct diameter")
        if self.stack_max_mm < self.stack_min_mm:
            raise ValueError("invalid stack interval")
        if bool(self.assembly_no) != bool(self.ring):
            raise ValueError("assembly requires both ring and assembly_no")
        if self.capture and (not self.ring or self.built):
            raise ValueError("provide ring with capture instead of a separate built file")
        if self.ring:
            r = self.ring
            if (self.source.outward != "+z" or r.reference or r.built or r.project != self.project
                    or r.revision != self.revision or len({r.part_no, self.part_no, self.assembly_no}) != 3):
                raise ValueError("use +z, an independent ring interface and distinct numbers in one revision")
        return self


def _up(value, increment):
    step = Decimal(str(increment))
    return float((Decimal(str(value))/step).to_integral_value(rounding=ROUND_CEILING)*step)


def _cylinder(x, y, radius, height):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    return BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(x, y, 0), gp_Dir(0, 0, 1)), radius, height).Solid()


def _openings(body, plane, axes, sign):
    """Only inner loops are candidate holes. Outer circular edges are stock."""
    from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
    from OCP.BRepTools import BRepTools
    from OCP.GeomAbs import GeomAbs_Circle, GeomAbs_Plane
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_WIRE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS

    x, y, z = axes
    faces = TopExp_Explorer(body, TopAbs_FACE)
    found = []
    while faces.More():
        face = TopoDS.Face(faces.Current())
        faces.Next()
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Plane:
            continue
        flat = surface.Plane()
        if (abs(flat.Location().Coord()[z]-plane) > 1e-6
                or abs(abs(flat.Axis().Direction().Coord()[z])-1) > 1e-10):
            continue
        outside = BRepTools.OuterWire_s(face)
        loops = TopExp_Explorer(face, TopAbs_WIRE)
        while loops.More():
            wire = loops.Current()
            loops.Next()
            if outside.IsSame(wire):
                continue
            edges = TopExp_Explorer(wire, TopAbs_EDGE)
            arcs, angle = [], 0.
            while edges.More():
                curve = BRepAdaptor_Curve(TopoDS.Edge(edges.Current()))
                edges.Next()
                if curve.GetType() != GeomAbs_Circle:
                    raise ValueError("noncircular inner loop on end face")
                circle = curve.Circle()
                pt = circle.Location().Coord()
                arcs.append((pt[x], sign*pt[y], 2*circle.Radius()))
                angle += curve.LastParameter()-curve.FirstParameter()
            if abs(angle-math.tau) > 1e-7 or any(math.dist(arcs[0], arc) > 1e-7 for arc in arcs):
                raise ValueError("expected one complete circle per inner loop")
            found.append(arcs[0])
    return sorted(found)


def _pattern(req, data):
    from .learn.step_pair import _bounds, _common, _mounted, _read
    from .learn.step_scene import _local_geometry

    _local_geometry(data)
    body = _read(data)
    low, high = _bounds(body)
    z = "xyz".index(req.source.outward[1])
    x, y = (z+1) % 3, (z+2) % 3
    sign = 1 if req.source.outward.startswith("+") else -1
    near, far = (high[z], low[z]) if sign == 1 else (low[z], high[z])
    depth = abs(near-far)
    if depth <= req.source_thickness_error_mm:
        raise ValueError("invalid source depth budget")

    front, back = (_openings(body, side, (x, y, z), sign) for side in (near, far))
    if len(front) != sum(group.count for group in req.passages):
        raise ValueError("declare all circular openings on the contact side")
    # Center on the pattern, not the source bounding box. Reversing the outward
    # normal also reverses local Y so the placement is a rotation, never a mirror.
    u, v = [(min(col)+max(col))/2 for col in zip(*(pt[:2] for pt in front))]
    frame = [[s*int(i == axis) for i in range(3)]+[offset]
             for axis, s, offset in ((x, 1, -u), (y, sign, -v), (z, sign, -sign*far))]
    local = _mounted(body, frame)
    placement = [[frame[j][i] for j in range(3)]+[0.] for i in range(3)]
    placement[x][3], placement[y][3], placement[z][3] = u, sign*v, near
    holes = []
    for index, group in enumerate(req.passages, 1):
        sites = [pt for pt in front if abs(pt[2]-group.source_diameter_mm) < 1e-6]
        if len(sites) != group.count:
            raise ValueError("source opening count differs from interface")
        passage = Decimal(str(group.envelope_mm))/2+Decimal(str(group.radial_clearance_mm))
        radial_loss = Decimal(str(req.hole_radius_error_mm))+Decimal(str(req.position_error_mm))
        diameter = _up(2*(passage+radial_loss), req.drill_increment_mm)
        for a, b, d in sites:
            if sum(math.dist((a, b, d), other) < 1e-6 for other in back) != 1:
                raise ValueError("missing matching opposite opening")
            if Decimal(str(d))/2-Decimal(str(req.source_radius_error_mm)) < passage:
                raise ValueError("required envelope does not pass through source")
            # Test the entire depth, including interior counterbores or intersecting
            # passages that two identical end circles alone cannot rule out.
            px, py = a-u, b-v
            radial = diameter/2+req.hole_radius_error_mm+req.position_error_mm
            support = max(radial, d/2+req.source_radius_error_mm)+req.support_band_mm
            void = _common(local, _cylinder(px, py, d/2, depth))
            land = _common(local, _cylinder(px, py, support, depth))
            expected = math.pi*(support**2-(d/2)**2)*depth
            if (expected <= 1e-6 or void > 1e-7 or abs(land-void-expected) > max(1e-7, expected*1e-10)):
                raise ValueError("obstructed passage or interrupted support band")
            center = [0., 0., 0.]
            center[x], center[y], center[z] = a, sign*b, near
            holes.append(dict(group=index, xy_mm=[round(px, 9), round(py, 9)], diameter_mm=diameter,
                              source_diameter_mm=d, source_center_mm=center,
                              source_radial_margin_mm=d/2-req.source_radius_error_mm-float(passage),
                              mate_radial_margin_mm=float(Decimal(str(diameter))/2-radial_loss-passage), support_radius_mm=support,
                              support_volume_mm3=land, obstruction_mm3=void, max_radius_mm=radial))
    return holes, placement, depth


def _outline(req, holes):
    issues = []
    for a, b in combinations(holes, 2):
        distance = math.dist(a["xy_mm"], b["xy_mm"])
        if (distance < a["max_radius_mm"]+b["max_radius_mm"]+req.min_web_mm
                or distance < a["support_radius_mm"]+b["support_radius_mm"]):
            issues.append("hole_spacing")
            break
    def span(i):
        half = max(abs(row["xy_mm"][i])+max(row["support_radius_mm"]+req.position_error_mm, row["max_radius_mm"]
                   + max(req.min_web_mm, hole_edge_screen_mm(row["diameter_mm"]))) for row in holes)
        return _up(2*(half+req.edge_error_mm), req.stock_increment_mm)

    width, height = span(0), span(1)
    if width+2*req.edge_error_mm > req.maximum_width_mm or height+2*req.edge_error_mm > req.maximum_height_mm:
        issues.append("installation_envelope")
    return width, height, issues


def _solid(width, height, thickness, holes):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    body = BRepPrimAPI_MakeBox(gp_Pnt(-width/2, -height/2, 0), width, height, thickness).Solid()
    for h in holes:
        cutter = _cylinder(*h["xy_mm"], h["diameter_mm"]/2, thickness)
        op = BRepAlgoAPI_Cut(body, cutter)
        if not op.IsDone() or op.Shape().IsNull():
            raise ValueError("plate reconstruction failed")
        body = op.Shape()
    return body


def _trial(req, data, job, placement):
    source = req.ring.model_copy(update={"built": RingFile(file=req.source.file, sha256=req.source.sha256)})
    checked = plan_ring(source, built=data)
    if "job" not in checked:
        raise ValueError("source STEP does not match the independently selected ring")
    assembly = AssemblySpec(name="PlateFit", part_no=req.assembly_no, title="接口板试装",
                            components=[dict(id="Source", source="part:RingPlate", place=dict(mode="fixed")),
                                        dict(id="Mate", source="part:MatePlate",
                                             place=dict(mode="fixed", offset=[r[3] for r in placement]))])
    outer = checked["job"]["part"]["parameters"]["Outer"]
    dims = job["part"]["parameters"]
    rim = None
    if outer >= max(dims["Width"]+2*abs(placement[0][3]), dims["Height"]+2*abs(placement[1][3])):
        rim = dict(component="Source", axis="z", diameter_mm=outer)
    sheet = DrawingSpec(model=assembly.name, name="PlateFit_Assembly", sheet="A3", sections="none", assembly_rim=rim,
                        views=[dict(type=v) for v in ("front", "top", "left", "iso")],
                        bom_table=True, balloons=True, balloon_view="front",
                        notes=["仅试装孔位，不含紧固件。", "承载及配合待核，禁止投产。"],
                        title_block=dict(Project=req.project, revision=req.revision, designer="AI")).for_ai()
    return dict(jobs=[checked["job"], job], assembly=assembly.model_dump(mode="json"),
                assembly_drawing=sheet.planning_payload(), source_check=checked["export_check"])


def _verify(capture, observed, source, mate, placement, holes):
    from .ir.assembly_resolve import apply, same_frame, translate
    from .learn.step_pair import _common, _mounted
    from .learn.step_sections import _compare_solid

    if observed is None:
        raise ValueError("assembly readback required")
    parts, solids = observed
    checks = dict(exports={}, occurrences={}, errors=[], axis_errors_mm=[])
    poses = {}
    for role, expected, pose in (("ring", source, translate(0, 0, 0)),
                                 ("plate", mate, placement+[[0., 0., 0., 1.]])):
        entry = getattr(capture, role)
        (name, actual), = [(key, matrix) for key, (path, config, matrix) in parts.items()
                           if (path, config) == (entry.native, entry.configuration)]
        checks["occurrences"][role] = name
        poses[role] = actual
        if not same_frame(actual, pose):
            checks["errors"].append(role+"_pose")
        check = checks["exports"][role] = _compare_solid(solids[role], expected)
        if not check["matched"]:
            checks["errors"].append(role+"_export")
    if not checks["errors"]:
        for row in holes:
            mounted = apply(poses["plate"], [*row["xy_mm"], 0])
            axis = apply(poses["ring"], row["source_center_mm"])
            checks["axis_errors_mm"].append(math.dist(mounted, axis))
        if max(checks["axis_errors_mm"]) > 1e-6:
            checks["errors"].append("axis_alignment")
        overlap = _common(*[_mounted(solids[k], poses[k][:3]) for k in ("ring", "plate")])
        checks["overlap_mm3"] = overlap
        if overlap:
            checks["errors"].append("interference")
    checks["matched"] = not checks["errors"]
    return checks


def plan_mate(req, data, built=None, observed=None):
    from .learn.step_pair import _read
    from .learn.step_sections import _compare_solid

    holes, placement, depth = _pattern(req, data)
    width, height, issues = _outline(req, holes)
    result = dict(status="hold", production_release=False, purchase_authorized=False, basis=req.basis,
                  source_sha256=req.source.sha256, cost_basis=req.cost_basis, holes=holes,
                  width_mm=width, height_mm=height, source_from_plate_mm=placement, source_depth_mm=depth,
                  issues=issues, candidates={})
    if issues:
        return result
    scores = {}
    for key, offer in req.options.items():
        loss = req.source_thickness_error_mm+offer.thickness_error_mm
        total = depth+offer.thickness_mm
        row = result["candidates"][key] = dict(offer.model_dump(), stack_mm=[total-loss, total+loss], issues=[])
        if offer.thickness_error_mm >= offer.thickness_mm or total-loss < req.stack_min_mm or total+loss > req.stack_max_mm:
            row["issues"].append("stack")
        if offer.safety != "pass":
            row["issues"].append("safety_"+offer.safety)
        if not row["issues"]:
            scores[key] = Priorities(offer.residual_risk, offer.total_cost_minor, offer.manufacturing_difficulty,
                                     offer.installation_difficulty)
    ranking = result["comparison"] = shortlist(scores, cost_field="total_cost_minor")
    if ranking["status"] != "preferred_for_review":
        issues.append(ranking["status"])
        return result
    key, = ranking["preferred"]
    result["selected"] = key
    thickness = req.options[key].thickness_mm
    features = []
    for i in range(1, len(req.passages)+1):
        group = [h for h in holes if h["group"] == i]
        features.append(dict(feature="hole", name=f"Pass{i}", face="top", type="simple", depth="through",
                             size=group[0]["diameter_mm"], positions=[h["xy_mm"] for h in group]))
    part = PartSpec(name="MatePlate", title="通孔配套板", part_no=req.part_no, material=req.material,
                    surface_treatment="无", parameters=dict(Width=width, Height=height, Thickness=thickness),
                    base=dict(type="extrude", profile=dict(shape="rect", width="Width", height="Height"),
                              thickness="Thickness"), features=features)
    result["checks"] = summarize(check_part(resolve_part(part)))
    if not result["checks"]["passed"] or any(f["rule"] == "R002" for f in result["checks"]["findings"]):
        issues.append("part_rules")
        return result
    sheet = DrawingSpec(model=part.name, sheet="A3", sections="none", hole_table=True,
                        notes=["孔位试装，禁止投产。", "材料及承载待核。"],
                        title_block=dict(Project=req.project, revision=req.revision, designer="AI",
                                         Quantity="1", QuantityLayout="GBAboveDescription")).for_ai()
    if req.built:
        from .learn.step_scene import _local_geometry
        _local_geometry(built)
        check = result["export_check"] = _compare_solid(_read(built), _solid(width, height, thickness, holes))
        if not check["matched"]:
            issues.append("export_mismatch")
            return result
    if req.capture:
        result["capture"] = _verify(req.capture, observed, _read(data), _solid(width, height, thickness, holes),
                                    placement, holes)
        if not result["capture"]["matched"]:
            issues.append("assembly_readback")
            return result
    job = result["job"] = dict(part=part.model_dump(mode="json"), drawing=sheet.planning_payload())
    if req.ring:
        result["trial"] = _trial(req, data, job, placement)
    return result
