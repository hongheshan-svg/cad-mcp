"""Compile a centred pickup at simultaneous first touch, independent of CAD."""
import math
from pathlib import Path

from pydantic import model_validator

from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .ir import AssemblySpec, DrawingSpec
from .ir.assembly_resolve import euler_xyz, matmul, rotate_xyz, same_frame, translate
from .ir.common import Strict
from .jaw_load import JawLoads, screen_loads
from .jaw_route import JawRoute, review_route
from .learn.guide_travel import GuideReadback
from .learn.step_pair import _bounds, _mounted
from .stepped_joint import _rigid_matrix


class ContactReadback(GuideReadback):
    drive: RouteExport
    finger: RouteExport
    product: RouteExport


class JawContact(Strict):
    product: Label
    assembly_no: Label
    readback: ContactReadback | None = None
    loads: JawLoads | None = None
    route: JawRoute | None = None

    @model_validator(mode="after")
    def require_contact(self):
        if self.loads and not self.readback:
            raise ValueError("loads require final contact assembly readback")
        if self.route and not self.readback:
            raise ValueError("route requires final contact assembly readback")
        return self


def plan_contact(req, report, solids, seats):
    target = req.contact
    product = req.pickup.products[target.product]
    name = Path(product.source.native).name
    files = {"contactdrive.sldprt", "stepjaw.sldprt", name.casefold(), Path(req.drive.native).name.casefold()}
    if len(files) != 4 or not name.casefold().endswith(".sldprt"):
        raise ValueError("contact trial requires distinct product, drive, copy and finger files")
    pose = _rigid_matrix(product.drive_from_product_mm)
    offset, angles = [row[3] for row in pose[:3]], euler_xyz(pose)
    if not same_frame(matmul(translate(*offset), rotate_xyz(*angles)), pose, tol=1e-8):
        raise ValueError("product orientation cannot be represented in the trial")
    sides = report["pickup"]["products"][target.product]["sides"]
    delta = sides[0]["contact_at_mm"]
    if not 0 < delta <= req.pickup.travel_mm or abs(delta-sides[1]["contact_at_mm"]) > 1e-7:
        raise ValueError("require simultaneous contact at a positive symmetric opening")
    rows = [dict(id="Drive", source="file:ContactDrive.SLDPRT", place=dict(mode="fixed"))]
    moves = [0.] * len(solids)
    fingers = report["trial"]["assembly"]["components"][1:]
    for sign, (index, _, _), finger in zip((-1, 1), seats, fingers, strict=True):
        moves[index] = sign*delta
        place = finger["place"]
        x, y, z = place["offset"]
        rows.append(dict(id=finger["id"], source="file:StepJaw.SLDPRT",
                         place=dict(place, offset=[x, y+moves[index], z])))
    rows.append(dict(id="Product", source="file:"+name,
                     place=dict(mode="fixed", offset=offset, rotate=angles)))
    asm = AssemblySpec(name="JawContactTrial", title="双指带件接触试装", part_no=target.assembly_no, components=rows)
    sheet = DrawingSpec(
        model=asm.name, sheet="A2", projection="first_angle", scale=2, sections="none",
        views=[dict(type=v) for v in ("front", "top", "left", "iso")],
        title_block=dict(designer="AI", revision="01"), bom_table=True, balloons=True, balloon_view="top",
        notes=["仅作静态接触试装，禁止据此投产或运行。", "工件为试装参照，气爪为移位副本。",
               f"两滑块各向外移 {delta:.6f}，图示位置不作机床指令。", "紧固、夹力、失压防护和带件路径另核。"])
    report["contact"] = dict(
        product=target.product, production_release=False, motion_authorized=False,
        drive_copy=dict(source_sha256=req.drive.native_sha256, configuration=req.drive.configuration,
                        bodies=[dict(box_mm=[*lo, *hi], dy_mm=dy)
                                for (lo, hi), dy in zip(map(_bounds, solids), moves, strict=True)]),
        assembly=asm.model_dump(mode="json"), drawing=sheet.model_dump(mode="json"))


def _difference(a, b):
    from .learn.step_pair import _common, _volume

    common = _common(a, b)
    va, vb = _volume(a), _volume(b)
    if min(va, vb) <= 0:
        raise ValueError("empty contact witness")
    return max(abs(va-common), abs(vb-common))


def drive_differences(source, moved, plan):
    """Body names and STEP traversal order can change on export."""
    remaining = list(moved)
    errors = []
    for solid, spec in zip(source, plan["bodies"], strict=True):
        expected = _mounted(solid, translate(0, spec["dy_mm"], 0)[:3])
        bounds = _bounds(expected)
        candidates = [i for i, actual in enumerate(remaining)
                      if all(math.dist(a, b) <= 1e-5 for a, b in zip(_bounds(actual), bounds))]
        if len(candidates) != 1:
            raise ValueError("contact drive body absent or moved to an unexpected position")
        errors.append(_difference(expected, remaining.pop(candidates[0])))
    if remaining:
        raise ValueError("unexpected extra bodies in contact drive")
    return errors


def _patch(faces, pads):
    """Sum areas and first moments over all coplanar islands on one side."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    pieces = []
    for face in faces:
        for pad in pads:
            op = BRepAlgoAPI_Common(face, pad)
            if not op.IsDone() or op.Shape().IsNull():
                raise ValueError("cannot measure contact patch")
            props = GProp_GProps()
            BRepGProp.SurfaceProperties_s(op.Shape(), props)
            area = props.Mass()
            if not math.isfinite(area) or area < 0:
                raise ValueError("invalid contact patch")
            if area:
                pieces.append((area, props.CentreOfMass().Coord(), _bounds(op.Shape())))
    area = sum(a for a, _, _ in pieces)
    if not area:
        return dict(area_mm2=0.)
    center = [sum(a*c[i] for a, c, _ in pieces)/area for i in range(3)]
    radius = max(math.hypot(max(abs(p[0]-center[0]) for p in bounds),
                            max(abs(p[2]-center[2]) for p in bounds)) for _, _, bounds in pieces)
    return dict(area_mm2=area, center_mm=center, outer_radius_mm=radius,
                x_range_mm=[min(lo[0] for _, _, (lo, hi) in pieces),
                            max(hi[0] for _, _, (lo, hi) in pieces)])


def verify_contact(req, report, source, moved, finger, product, original, records, *, obstacles=None, members=None):
    """Measure actual mounted contacts without snapping either finger into position."""
    from .ir.assembly_resolve import invert_rigid
    from .jaw_fit import EPS, _audit, _expected_finger, _interface
    from .jaw_pickup import _planes
    from .learn.jaw_readback import match_jaw_trial
    from .learn.step_pair import _common

    if "contact" not in report:
        raise ValueError("resolve the jaw proposal before binding contact")
    trial = report["contact"]
    capture = req.contact.readback
    item = req.pickup.products[req.contact.product]
    # A file set alone cannot bind the STEP and mass readings to their roles.
    # BOM properties can change a workspace copy's digest, so bind the final
    # native revision to the installation and compare geometry to the original.
    sources = dict(Drive=capture.drive, Minus=capture.finger, Plus=capture.finger, Product=capture.product)
    if (capture.drive.configuration != req.drive.configuration
            or capture.product.configuration != item.source.configuration):
        raise ValueError("expected the registered contact files and configurations")
    if len({(ref.native_sha256, ref.configuration) for ref in (req.drive, *sources.values())}) != 4:
        raise ValueError("expected distinct original drive, moved drive, finger and product identities")
    names, digest, parts = match_jaw_trial(
        trial["assembly"]["components"], capture, records, sources,
        dict(Drive=moved, Minus=[finger], Plus=[finger], Product=[product]))
    check = records["interference"]
    inverse = invert_rigid(parts[names["Drive"]][2])

    def mount(shape, key):
        return _mounted(shape, matmul(inverse, parts[names[key]][2])[:3])

    issues = report["issues"]
    errors = drive_differences(source, moved, trial["drive_copy"])
    geometry = dict(drive=errors, product=_difference(product, original),
                    finger=_difference(finger, _expected_finger(report["parameters"])))
    if max(*errors, geometry["product"], geometry["finger"]) > EPS:
        issues.append("contact_geometry")
    seats, _ = _interface(moved, req.mouth_mm)
    fingers = [mount(finger, key) for key in ("Minus", "Plus")]
    fit = _audit(req, moved, seats, fingers)
    if not fit["seated"]:
        issues.append("contact_mount")
    work = mount(product, "Product")
    overlap = [_common(work, body) for body in moved]
    if check["count"] or any(overlap):
        issues.append("contact_interference")
    sides, patches = [], []
    pickup = report["pickup"]
    expected = pickup["products"][req.contact.product]["sides"]
    for sign, pad, nominal in zip((-1, 1), fingers, expected, strict=True):
        edge = sign*(pickup["opening_mm"]/2 + nominal["contact_at_mm"])
        patch = _patch(list(_planes(work, sign, edge)), list(_planes(pad, -sign, edge)))
        patches.append(patch)
        area = patch["area_mm2"]
        common = _common(work, pad)
        sides.append(dict(side=sign, area_mm2=area, overlap_mm3=common, expected_mm2=nominal["area_mm2"]))
        if common > EPS or area+EPS < item.min_area_mm2 or abs(area-nominal["area_mm2"]) > EPS:
            issues.append("contact_patch")
    issues[:] = list(dict.fromkeys(issues))
    report["contact_readback"] = dict(
        assembly_sha256=digest, occurrences=names, exact_interferences=check["count"], fit=fit,
        volume_errors_mm3=geometry, drive_product_overlap_mm3=overlap, sides=sides,
        source=capture.model_dump(mode="json"), matched=not issues)
    if issues:
        report.pop("contact")
        report.pop("trial")
        return
    if req.contact.loads:
        pose = matmul(inverse, parts[names["Product"]][2])
        report["grip_review"] = screen_loads(req, report, moved, finger, product, pose, patches)
    if route := req.contact.route:
        if route.error_mm < item.error_mm:
            raise ValueError("route uncertainty must cover product pickup error")
        moving = dict(Product=work, Minus=fingers[0], Plus=fingers[1])
        moving.update({f"Drive[{i}]": body for i, body in enumerate(moved)})
        report["route_review"] = review_route(route, moving, obstacles, digest, members=members)
