"""Design or adapt a round or corner-clipped plate with a single equal through-hole pattern."""
import math
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .drawing_delivery import Digest, Label
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .rules import check_part, hole_edge_screen_mm, summarize
from .selection_order import Priorities, shortlist

_Size = Annotated[float, Field(gt=0, le=10000, strict=True)]
_Loss = Annotated[float, Field(ge=0, le=10000, strict=True)]
_Score = Annotated[int, Field(ge=0, strict=True)]


class RingFile(Strict):
    file: Label
    sha256: Digest


class RingInterface(Strict):
    bore_mm: _Size
    thickness_mm: _Size
    pcd_mm: _Size
    hole_mm: _Size
    count: int = Field(strict=True, ge=3, le=36)
    start_deg: float = Field(strict=True, ge=-360, le=360)


class _Offer(Strict):
    basis: Label
    safety: Literal["pass", "fail", "unknown"]
    residual_risk: _Score
    total_cost_minor: _Score | None = None
    manufacturing_difficulty: _Score | None = None
    installation_difficulty: _Score | None = None


class RingOption(_Offer):
    outer_mm: _Size


class FlangeSize(Strict):
    width_mm: _Size
    height_mm: _Size
    chamfer_mm: _Size

    @model_validator(mode="after")
    def four_sides(self):
        if self.chamfer_mm*2 >= min(self.width_mm, self.height_mm):
            raise ValueError("chamfer must leave four straight sides")
        return self


class FlangeOption(_Offer):
    stock: FlangeSize


class _PlateRequest(Strict):
    project: Label
    revision: Label
    part_no: Label
    material: Label
    basis: Label
    cost_basis: Label
    interface: RingInterface | None = None
    reference: RingFile | None = None
    minimum_web_mm: _Size
    bore_radius_error_mm: _Loss
    hole_radius_error_mm: _Loss
    center_error_mm: _Loss
    built: RingFile | None = None

    @model_validator(mode="after")
    def one_source(self):
        if (self.interface is None) == (self.reference is None):
            raise ValueError("provide exactly one of interface and reference")
        return self


class RingRequest(_PlateRequest):
    maximum_outer_mm: _Size
    outer_radius_error_mm: _Loss
    options: dict[Label, RingOption] = Field(min_length=1, max_length=64)


class FlangeRequest(_PlateRequest):
    maximum_width_mm: _Size
    maximum_height_mm: _Size
    edge_error_mm: _Loss = Field(description="Maximum inward/outward offset normal to each straight or cut edge")
    options: dict[Label, FlangeOption] = Field(min_length=1, max_length=64)


def _centers(port):
    for i in range(port.count):
        angle = math.radians(port.start_deg) + math.tau*i/port.count
        yield (port.pcd_mm/2*math.cos(angle), port.pcd_mm/2*math.sin(angle))


def _flange_blank(stock, height):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.gp import gp_Pnt, gp_Vec

    x, y, c = stock.width_mm/2, stock.height_mm/2, stock.chamfer_mm
    wire = BRepBuilderAPI_MakePolygon()
    for u, v in [(x-c, y), (-x+c, y), (-x, y-c), (-x, -y+c),
                 (-x+c, -y), (x-c, -y), (x, -y+c), (x, y-c)]:
        wire.Add(gp_Pnt(u, v, 0))
    wire.Close()
    face = BRepBuilderAPI_MakeFace(wire.Wire()).Face()
    return BRepPrimAPI_MakePrism(face, gp_Vec(0, 0, height)).Shape()


def _solid(port, outer):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    height = port.thickness_mm
    body = (_flange_blank(outer, height) if isinstance(outer, FlangeSize)
            else BRepPrimAPI_MakeCylinder(outer/2, height).Solid())
    cutters = [(0., 0., port.bore_mm)] + [(x, y, port.hole_mm) for x, y in _centers(port)]
    for x, y, d in cutters:
        axis = gp_Ax2(gp_Pnt(x, y, -1), gp_Dir(0, 0, 1))
        cut = BRepAlgoAPI_Cut(body, BRepPrimAPI_MakeCylinder(axis, d/2, height+2).Solid())
        if not cut.IsDone() or cut.Shape().IsNull():
            raise ValueError("cannot reconstruct ring")
        body = cut.Shape()
    return body


def _closed_rims(body):
    """STEP writers may store a full circle as one closed edge instead of two trims."""
    from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Circle, GeomAbs_Plane
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS

    faces = TopExp_Explorer(body, TopAbs_FACE)
    while faces.More():
        face = TopoDS.Face(faces.Current())
        faces.Next()
        if BRepAdaptor_Surface(face).GetType() != GeomAbs_Plane:
            continue
        edges = TopExp_Explorer(face, TopAbs_EDGE)
        while edges.More():
            curve = BRepAdaptor_Curve(TopoDS.Edge(edges.Current()))
            edges.Next()
            if curve.GetType() == GeomAbs_Circle and abs(curve.LastParameter()-curve.FirstParameter()-math.tau) < 1e-9:
                circle = curve.Circle()
                yield circle.Location().Coord(), circle.Axis().Direction().Coord(), circle.Radius()


def measure_ring(data, *, clipped=False):
    """Use the outside envelope as datum. Verify both ends and the full solid."""
    from .learn.step_pair import _bounds, _mounted, _read
    from .learn.step_scene import _local_geometry
    from .learn.step_sections import _compare_solid

    rims, _ = _local_geometry(data)
    body = _read(data)
    rims.extend(_closed_rims(body))
    holes = len(rims)//2 - (1 if clipped else 2)
    if not 3 <= holes <= 36 or len(rims) % 2:
        raise ValueError("expected two ends with one bore and 3 to 36 mounting holes")
    low, high = _bounds(body)
    normal = max(rims, key=lambda r: r[2])[1]
    z = max(range(3), key=lambda i: abs(normal[i]))
    x, y = (z+1) % 3, (z+2) % 3
    if any(abs(abs(axis[z])-1) > 1e-9 for _, axis, _ in rims):
        raise ValueError("expected axis-aligned parallel circular edges")
    ends = []
    for plane in (low[z], high[z]):
        rings = sorted(((pt[x], pt[y], r) for pt, _, r in rims if abs(pt[z]-plane) < 1e-6),
                       key=lambda item: -item[2])
        if len(rings)*2 != len(rims):
            raise ValueError("expected two matching planar ends without shoulders")
        ends.append(rings)
    if clipped:
        cx, cy = (low[x]+high[x])/2, (low[y]+high[y])/2
        inside = ends[0]
    else:
        (cx, cy, radius), *inside = ends[0]
    central = [(u, v, r) for u, v, r in inside if math.hypot(u-cx, v-cy) < 1e-6]
    if len(central) != 1:
        raise ValueError("expected a concentric bore")
    bolts = [(u-cx, v-cy, r) for u, v, r in inside if (u, v, r) != central[0]]
    phase = min(math.degrees(math.atan2(v, u)) % 360 for u, v, _ in bolts)
    if abs(phase-360/len(bolts)) < 1e-8:
        phase = 0.
    port = RingInterface(bore_mm=round(2*central[0][2], 9), thickness_mm=round(high[z]-low[z], 9),
                         pcd_mm=round(2*math.hypot(*bolts[0][:2]), 9), hole_mm=round(2*bolts[0][2], 9),
                         count=len(bolts), start_deg=round(phase, 9))
    nominal = [(cx, cy, port.bore_mm/2)]
    if not clipped:
        nominal.append((cx, cy, radius))
    nominal.extend((cx+u, cy+v, port.hole_mm/2) for u, v in _centers(port))
    for rings in ends:
        remaining = rings.copy()
        for pt in nominal:
            matches = [r for r in remaining if math.dist(r, pt) <= 1e-6]
            if len(matches) != 1:
                raise ValueError("unequal hole size, pitch, phase or opposite end")
            remaining.remove(matches[0])
    frame = [[int(axis == i) for i in range(3)]+[-offset] for axis, offset in zip((x, y, z), (cx, cy, low[z]))]
    local = _mounted(body, frame)
    if clipped:
        # Support in the +X,+Y diagonal recovers one nominal leg. The Boolean
        # comparison below must still prove all four corners and the entire interior.
        k = math.sqrt(.5)
        _, diagonal = _bounds(_mounted(local, [[k, k, 0, 0], [-k, k, 0, 0], [0, 0, 1, 0]]))
        w, h = high[x]-low[x], high[y]-low[y]
        outer = FlangeSize(width_mm=round(w, 9), height_mm=round(h, 9),
                           chamfer_mm=round((w+h)/2-diagonal[0]/k, 9))
        source = outer.model_dump()
    else:
        outer = round(2*radius, 9)
        source = dict(outer_mm=outer)
    check = _compare_solid(local, _solid(port, outer))
    if not check["matched"]:
        raise ValueError("unmodelled stock, recess or hole bottom in plate reference")
    return port, dict(**source, to_local_mm=frame, source_check=check)


def _screen(request, port, outer):
    # Radius bounds include eccentricity relative to the same datum.
    r = port.pcd_mm/2
    hole = port.hole_mm/2 + request.hole_radius_error_mm
    loss = hole + request.center_error_mm
    webs = dict(inner=r-loss-port.bore_mm/2-request.bore_radius_error_mm,
                adjacent=2*(r*math.sin(math.pi/port.count)-loss))
    limit = max(request.minimum_web_mm, hole_edge_screen_mm(port.hole_mm))
    bore_limit = hole_edge_screen_mm(port.bore_mm)
    bore = port.bore_mm/2 + request.bore_radius_error_mm
    if isinstance(outer, FlangeSize):
        a, b, c = outer.width_mm/2, outer.height_mm/2, outer.chamfer_mm
        e = request.edge_error_mm
        # A disk fits in the convex outline iff it fits behind every supporting line.
        pts = [(abs(x), abs(y)) for x, y in _centers(port)]
        x_max, y_max = max(x for x, _ in pts), max(y for _, y in pts)
        xy_max = max(x+y for x, y in pts)
        webs.update(x_side=a-x_max-e-loss, y_side=b-y_max-e-loss,
                    diagonal=(a+b-c-xy_max)/math.sqrt(2)-e-loss)
        bore_edge = min(a, b, (a+b-c)/math.sqrt(2))-e-bore
        oversize = 2*(a+e) > request.maximum_width_mm or 2*(b+e) > request.maximum_height_mm
        guidance = dict(minimum_width_mm=2*(max(x_max+loss+limit, bore+bore_limit)+e),
                        minimum_height_mm=2*(max(y_max+loss+limit, bore+bore_limit)+e),
                        maximum_chamfer_mm=a+b-max(xy_max+math.sqrt(2)*(e+loss+limit),
                                                    math.sqrt(2)*(e+bore+bore_limit)))
    else:
        e = request.outer_radius_error_mm
        webs["outer"] = outer/2-e-r-loss
        bore_edge = outer/2-e-bore
        oversize = outer+2*e > request.maximum_outer_mm
        guidance = dict(minimum_outer_mm=2*(max(limit+r+loss, bore+bore_limit)+e))
    issues = [name for name, value in webs.items() if value < limit]
    if bore_edge < bore_limit:
        issues.append("bore_edge_screen")
    if oversize:
        issues.append("installation_envelope")
    return dict(webs_mm=webs, required_mm=limit, issues=issues,
                bore_edge_mm=bore_edge, required_bore_edge_mm=bore_limit, **guidance)


def plan_ring(request, reference=None, built=None):
    clipped = isinstance(request, FlangeRequest)
    port = request.interface
    result = dict(status="hold", production_release=False, purchase_authorized=False, basis=request.basis,
                  cost_basis=request.cost_basis, issues=[], candidates={})
    if request.reference:
        port, sample = measure_ring(reference, clipped=clipped)
        stock = FlangeSize(**{k: sample[k] for k in FlangeSize.model_fields}) if clipped else sample["outer_mm"]
        result["reference"] = dict(sample, sha256=request.reference.sha256,
                                   screen=_screen(request, port, stock))
    result["interface"] = port.model_dump()
    scores = {}
    for name, offer in request.options.items():
        stock = offer.stock if clipped else offer.outer_mm
        row = result["candidates"][name] = dict(offer.model_dump(), **_screen(request, port, stock))
        if offer.safety != "pass":
            row["issues"].append("safety_"+offer.safety)
        if not row["issues"]:
            scores[name] = Priorities(offer.residual_risk, offer.total_cost_minor,
                                      offer.manufacturing_difficulty, offer.installation_difficulty)
    ranking = result["comparison"] = shortlist(scores, cost_field="total_cost_minor")
    if ranking["status"] != "preferred_for_review":
        result["issues"].append(ranking["status"])
        return result
    selected, = ranking["preferred"]
    result["selected"] = selected
    offer = request.options[selected]
    if clipped:
        outer = offer.stock
        name, title = "FlangePlate", "切角接口板"
        params = dict(Width=outer.width_mm, Height=outer.height_mm, Corner=outer.chamfer_mm)
        profile = dict(shape="rect", width="Width", height="Height")
        finishes = [dict(feature="chamfer", name="Corners", edges="outer_vertical", size="Corner")]
    else:
        outer = offer.outer_mm
        name, title = "RingPlate", "等分孔接口环板"
        params = dict(Outer=outer)
        profile = dict(shape="circle", diameter="Outer")
        finishes = []
    part = PartSpec(name=name, title=title, part_no=request.part_no,
                    material=request.material, surface_treatment="无",
                    parameters=dict(**params, Thickness=port.thickness_mm, Bore=port.bore_mm,
                                    PCD=port.pcd_mm, MountD=port.hole_mm, Count=port.count, Phase=port.start_deg),
                    base=dict(type="extrude", profile=profile, thickness="Thickness"),
                    features=[dict(feature="hole", name="BoreCut", face="top", type="simple",
                                   size="Bore", depth="through", positions=[[0, 0]]),
                              dict(feature="hole", name="Mount", face="top", type="simple",
                                   size="MountD", depth="through", pattern=dict(kind="circular",
                                   radius="PCD/2", count="Count", start_angle="Phase")), *finishes])
    result["checks"] = summarize(check_part(resolve_part(part)))
    if not result["checks"]["passed"] or any(f["rule"] == "R002" for f in result["checks"]["findings"]):
        result["issues"].append("part_rules")
        return result
    sheet = DrawingSpec(model=part.name, sheet="A3", sections="none",
                        title_block=dict(Project=request.project, revision=request.revision, designer="AI",
                                         Quantity="1", QuantityLayout="GBAboveDescription"),
                        notes=["孔位与装配空间试验，禁止投产。", "材料及承载待核。"]).for_ai()
    if request.built:
        from .learn.step_pair import _read
        from .learn.step_sections import _compare_solid

        check = result["export_check"] = _compare_solid(_read(built), _solid(port, outer))
        if not check["matched"]:
            result["issues"].append("export_mismatch")
            return result
    result["job"] = dict(part=part.model_dump(mode="json"), drawing=sheet.planning_payload())
    return result
