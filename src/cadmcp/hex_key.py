"""Conservative continuous re-indexing envelopes for straight-ended L-shaped hex keys."""
import math

from pydantic import Field, model_validator

from .blind_fastening import InstalledBlindJoint, _review_joint, _screw_contexts
from .drawing_delivery import Label
from .ir.common import Strict
from .slot_layout import Allowance, Length

STEP = 15
INDEX = 60


class KeyPose(Strict):
    code: Label = Field(max_length=100)
    source: Label = Field(max_length=1024)
    across_flats_mm: Length
    inserted_leg_mm: Length = Field(description="插入端端面至折弯外缘的轴向总长")
    cross_leg_mm: Length = Field(description="横臂含折弯的总长，按距轴最大半径保守使用")
    grip_center_mm: Length = Field(gt=1e-4, description="握持球心距插入轴的半径")
    list_price: Allowance | None = None


class KeyStudy(Strict):
    basis: Label = Field(max_length=1024)
    socket_af_mm: Length
    insertion_mm: Length = Field(description="最大插入深度，含误差")
    elbow_loss_mm: Length = Field(description="从折弯外缘向内包住整个弯头及横臂所需的轴向宽度上界")
    length_error_mm: Allowance
    radial_allowance_mm: Allowance
    exit_reserve_mm: Length
    grip_radius_mm: Length
    currency: str | None = Field(None, pattern="^[A-Z]{3}$")
    poses: list[KeyPose] = Field(min_length=1, max_length=12)

    @model_validator(mode="after")
    def distinct(self):
        codes = [k.code.strip().casefold() for k in self.poses]
        if len(set(codes)) != len(codes) or not all(codes):
            raise ValueError("give each key and insertion direction a unique code")
        if not self.currency and any(k.list_price is not None for k in self.poses):
            raise ValueError("supply the catalogue currency")
        return self

    def check_socket(self, screws):
        if (self.insertion_mm >= screws.head_height_mm
                or 2*self.socket_af_mm/math.sqrt(3) >= screws.head_diameter_mm
                or self.elbow_loss_mm < 2*self.socket_af_mm/math.sqrt(3)):
            raise ValueError("check socket depth, across flats and elbow envelope")


class KeyExport(Strict):
    pose_code: Label
    site: int = Field(strict=True, ge=0, description="孔位序号，从 0 开始")
    angle_deg: float = Field(strict=True, ge=0, lt=360, description="相对该孔 zero，以外拔向为正轴")
    bend_radius_mm: Length = Field(description="检具中心线弯曲半径")
    context_paths: list[Label] = Field(default_factory=list, max_length=24)


class HexKeyFastening(InstalledBlindJoint):
    driver: KeyStudy
    export: KeyExport | None = None

    @model_validator(mode="after")
    def validate_study(self):
        d = self.driver
        if self.expected_count*len(self.screws.options)*len(d.poses) > 128:
            raise ValueError("split large hex key studies")
        if self.export and (self.export.site >= self.expected_count or self.export.pose_code not in
                            {p.code for p in d.poses}):
            raise ValueError("select a declared pose and hole")
        d.check_socket(self.screws)
        return self


def _windows(clear):
    """Unwrap the seam. A 120 degree window allows any unknown hex clocking plus one index."""
    if len(clear) != 360//STEP:
        raise ValueError("incomplete revolution")
    if all(clear):
        return [[0, 360]]
    result = []
    for i, ok in enumerate(clear):
        if ok and not clear[i-1]:
            j = i+1
            while clear[j % len(clear)]:
                j += 1
            result.append([i*STEP, j*STEP])
    return result


def _reference(axis):
    # Project the least parallel cardinal axis into the plane of the socket.
    j = min(range(3), key=lambda i: abs(axis[i]))
    v = [float(i == j)-axis[j]*x for i, x in enumerate(axis)]
    return [x/math.hypot(*v) for x in v]


def _sector(origin, axis, zero, angle, low, high, inner, outer):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeRevol
    from OCP.gp import gp_Ax1, gp_Dir, gp_Pnt, gp_Vec

    pivot = gp_Ax1(gp_Pnt(*origin), gp_Dir(*axis))
    radial = gp_Vec(*zero).Rotated(pivot, math.radians(angle)).Coord()
    poly = BRepBuilderAPI_MakePolygon()
    for z, r in ((low, inner), (low, outer), (high, outer), (high, inner)):
        poly.Add(gp_Pnt(*(x+z*n+r*u for x, n, u in zip(origin, axis, radial))))
    poly.Close()
    face = BRepBuilderAPI_MakeFace(poly.Wire()).Face()
    return BRepPrimAPI_MakeRevol(face, pivot, math.radians(STEP)).Shape()


def _contacts(probe, radius, scene, bounds):
    from .learn.step_scene import EPS, _enclosing_box, _near
    from .learn.translation import _gap

    box = _enclosing_box(probe)
    expanded = tuple(tuple(x+sign*radius for x in end) for sign, end in zip((-1, 1), box))
    return sorted(k for k, b in bounds.items() if _near(expanded, b) and _gap(probe, scene[k]) <= radius+EPS)


def _arcs(row, pose, d, joint, scene, bounds, inventory):
    origin, axis = row["origin_mm"], row["outward"]
    zero = _reference(axis)
    # Bound every axial position, including insertion, thread travel, pulling out
    # to re-index, and removing the screw. No angular point sampling.
    far = joint.head_height_mm + pose.inserted_leg_mm
    low = far-d.length_error_mm-d.insertion_mm-d.elbow_loss_mm
    high = far+d.length_error_mm+row["stroke_mm"]
    allowance = max(joint.radial_allowance_mm, d.radial_allowance_mm)
    radius = pose.across_flats_mm/math.sqrt(3)
    bands = {"arm": (0., pose.cross_leg_mm+d.length_error_mm, radius+allowance),
             "grip": (pose.grip_center_mm-radius, pose.grip_center_mm+radius, d.grip_radius_mm+allowance)}
    clear = []
    issues = []
    for angle in range(0, 360, STEP):
        hits = {}
        for name, (inner, outer, margin) in bands.items():
            sector = _sector(origin, axis, zero, angle, low, high, inner, outer)
            keys = _contacts(sector, margin, scene, bounds)
            if keys:
                hits[name] = keys
        clear.append(not hits)
        if hits:
            issues.append(dict(start_deg=angle, hits=hits))
    arcs = _windows(clear)
    widest = max((b-a for a, b in arcs), default=0)
    proxies = sorted({k for issue in issues for keys in issue["hits"].values()
                      for k in keys if inventory.get(k, {}).get("proxy")})
    starts = [[a, b-INDEX] for a, b in arcs if b-a >= 2*INDEX] if widest < 360 else [[0, 360]]
    return dict(zero=zero, axial_span_mm=[low, high], windows_deg=arcs, max_arc_deg=widest,
                positive_index_starts_deg=starts,
                excluded=issues, proxy_contacts=proxies,
                mode="full_turn" if widest == 360 else "reindex" if widest >= 2*INDEX else "review")


def _fit(pose, d):
    if pose.across_flats_mm != d.socket_af_mm:
        return "wrong_across_flats"
    if pose.inserted_leg_mm-d.length_error_mm <= d.insertion_mm+d.elbow_loss_mm:
        return "insufficient_straight_leg"
    if not d.elbow_loss_mm < pose.grip_center_mm < pose.cross_leg_mm-d.length_error_mm-pose.across_flats_mm:
        return "grip_outside_straight_arm"
    return None


def _screen_keys(joint, option, d, shapes, inventory):
    from .learn.step_access import check_access
    from .learn.step_scene import AccessSweep

    stroke = option.length_mm+option.length_error_mm+joint.sites[0].seat_depth_mm+d.exit_reserve_mm
    poses = {k.code: dict(failure=_fit(k, d), sites=[], ideal_tangential_n_per_nm=1000/k.grip_center_mm)
             for k in d.poses}
    usable = [k for k in d.poses if not poses[k.code]["failure"]]
    for i, site, scene, bounds, conflicts, penetration in _screw_contexts(joint, option, shapes, inventory):
        requests = [AccessSweep(
            site=i, name=f"key{n}", plate=site.plate, entry_mm=site.entry_mm, basis=d.basis,
            stroke_mm=stroke, radial_allowance_mm=max(d.radial_allowance_mm, joint.radial_allowance_mm),
            sections=[dict(name="head", length_mm=joint.head_height_mm, diameter_mm=joint.head_diameter_mm),
                      dict(name="shaft", length_mm=k.inserted_leg_mm+d.length_error_mm,
                           diameter_mm=2*k.across_flats_mm/math.sqrt(3))]) for n, k in enumerate(usable)]
        rows = check_access(scene, bounds, joint.sites, requests, set())
        for pose, row in zip(usable, rows, strict=True):
            row.update(shank_contacts=conflicts, shank_penetration=penetration, mode="review")
            if row["status"] == "clear" and not conflicts:
                row.update(_arcs(row, pose, d, joint, scene, bounds, inventory))
            row["axial_status"] = row.pop("status")
            poses[pose.code]["sites"].append(row)
    common = [k.code for k in usable if all(r["mode"] != "review" for r in poses[k.code]["sites"])]
    continuous = [code for code in common if all(r["mode"] == "full_turn" for r in poses[code]["sites"])]
    return dict(stroke_mm=stroke, poses=poses, common_poses=common, continuous_poses=continuous,
                sector_deg=STEP, hex_index_deg=INDEX, unknown_phase_window_deg=2*INDEX)


def plan_hex_key(request, snapshot, load):
    from .learn.key_export import export_key

    q = HexKeyFastening.model_validate(request)
    result = _review_joint(q, snapshot, load, _screen_keys, "common_poses",
                           "static_capture_hex_key_index_and_removal_envelopes",
                           export=export_key if q.export else None)
    result["pending"].extend(["socket_and_elbow_dimensions", "hand_posture_and_torque",
                              "real_reindex_clearance", "total_installed_cost"])
    return result
