"""Lay out a common plate from mounting rows and registered inline valve ports."""
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .guided_axis import _Input
from .ir import DrawingSpec, PartSpec
from .ir.resolve import resolve_part
from .mount_anchor import AnchorCheck, SupportStrip, screen_anchors, strip_lands
from .rules import check_part, hole_edge_screen_mm, summarize
from .slot_layout import Allowance, Length

EPS = 1e-5


class MountSite(_Input):
    occurrence: Label
    # In a right-handed seat frame: +X along the anchor row from the near hole,
    # +Z out of the seat. Values are measured from the first hole on that face.
    anchor_x_mm: list[float] = Field(min_length=2, max_length=12)
    near_mm: list[float] = Field(min_length=3, max_length=3)
    far_mm: list[float] = Field(min_length=3, max_length=3)
    existing_grip_mm: Length
    bearing_limit_mm: Length = Field(description="各孔外侧完整平面可容纳的同心圆直径下限")

    @model_validator(mode="after")
    def datum(self):
        if self.anchor_x_mm[0] != 0 or any(a >= b for a, b in zip(self.anchor_x_mm, self.anchor_x_mm[1:])):
            raise ValueError("start the anchor row at zero and increase along +X")
        if max(map(abs, self.anchor_x_mm + self.near_mm + self.far_mm)) > 1e5:
            raise ValueError("mount coordinates exceed mm limits")
        return self


class InlineMount(_Input):
    basis: Label
    sites: list[MountSite] = Field(min_length=1, max_length=24)
    plate_no: Label
    spacer_no: Label
    material: Label
    treatment: Label
    revision: Label
    body_length_mm: Length
    axis_to_face_mm: Length
    hole_pitch_mm: Length
    axis_to_row_mm: Length
    valve_clearance_mm: Length
    anchor_clearance_mm: Length
    spacer_od_mm: Length
    thickness_mm: Length
    margin_mm: Length
    root_radius_mm: Length
    min_wall_mm: Length
    screw_lengths_mm: list[Length] = Field(min_length=1, max_length=64)
    min_engagement_mm: Length
    max_penetration_mm: Length
    stack_error_mm: Allowance
    strip: SupportStrip | None = None
    anchor: AnchorCheck | None = None

    @model_validator(mode="after")
    def distinct(self):
        if len({s.occurrence for s in self.sites}) != len(self.sites) or self.plate_no == self.spacer_no:
            raise ValueError("require distinct occurrences and part numbers")
        if self.min_engagement_mm > self.max_penetration_mm:
            raise ValueError("invalid fastener window")
        if self.anchor:
            if set(self.screw_lengths_mm) != {s.length_mm for s in self.anchor.options}:
                raise ValueError("anchor catalogue must cover the declared lengths exactly")
            total = self.anchor.grip_error_mm + max(s.length_error_mm for s in self.anchor.options)
            if total > self.stack_error_mm + 1e-9:
                raise ValueError("stack error must include grip and screw errors")
        return self


def _specs(q, x, y, height, qty):
    # All coordinates are driven from the first anchor and valve row centre.
    p = dict(X=x, Y=y, Span=q.hole_pitch_mm, Edge=q.margin_mm, Thick=q.thickness_mm,
             ValveD=q.valve_clearance_mm, AnchorD=q.strip.plate_bore_mm if q.strip else q.anchor_clearance_mm,
             Root=q.root_radius_mm)
    anchors = [[0., 0.]]
    for i, a in enumerate(q.sites[0].anchor_x_mm[1:], 1):
        p[f"Station{i}"] = a
        anchors.append([f"Station{i}", 0.])
    left, right, elbow = "X-Span/2-Edge", f"Station{len(anchors)-1}+Edge", "X+Span/2+Edge"
    profile = [[left, "-Edge"], [right, "-Edge"], [right, "Edge"], [elbow, "Edge"],
               [elbow, "Y+Edge"], [left, "Y+Edge"]]
    common = dict(material=q.material, surface_treatment=q.treatment)
    plate = PartSpec(name="ValveCarrier", part_no=q.plate_no, title="直通调速阀安装板",
                     parameters=p, **common,
                     base=dict(type="extrude", profile=dict(shape="polygon", points=profile), thickness="Thick"),
                     features=[dict(feature="hole", name="Base", type="simple", size="AnchorD", positions=anchors),
                               dict(feature="hole", name="Valve", type="simple", size="ValveD",
                                    positions=[["X-Span/2", "Y"], ["X+Span/2", "Y"]]),
                               dict(feature="fillet", name="Inside", edges="points", size="Root",
                                    points=[[elbow, "Edge", "Thick/2"]])])
    if q.strip:
        strip = q.strip
        row = q.sites[0].anchor_x_mm
        params = dict(Span=row[-1], End=strip.end_mm, W=strip.width_mm, H=height,
                      Bore=q.anchor_clearance_mm, Bevel=strip.bevel_mm)
        holes = [["-Span/2", 0]]
        for i, offset in enumerate(row[1:-1], 1):
            params[f"Offset{i}"] = offset
            holes.append([f"Offset{i}-Span/2", 0])
        holes.append(["Span/2", 0])
        spacer = PartSpec(name="ValveStrip", part_no=q.spacer_no, title="安装板支承条", **common,
                          parameters=params,
                          base=dict(type="extrude", profile=dict(shape="rect", width="Span+2*End",
                                                                  height="W"), thickness="H"),
                          features=[dict(feature="hole", name="Row", type="simple", size="Bore", positions=holes),
                                    dict(feature="chamfer", name="Foot", size="Bevel", edges="points",
                                         points=[[0, "-W/2", 0], [0, "W/2", 0]])])
    else:
        spacer = PartSpec(name="ValveSleeve", part_no=q.spacer_no, title="安装板隔套", **common,
                          parameters=dict(OD=q.spacer_od_mm, ID=q.anchor_clearance_mm, H=height),
                          base=dict(type="extrude", profile=dict(shape="circle", diameter="OD"), thickness="H"),
                          features=[dict(feature="hole", name="Pass", type="simple", size="ID", positions=[[0, 0]])])

    def output(part, count):
        notes = ["仅供空间试装，禁止加工、装机或投产。", "待复核孔位公差、夹持和装拆空间。"]
        if part is plate:
            notes.append(f"立臂宽 {q.hole_pitch_mm+2*q.margin_mm:g}，底边带宽 {2*q.margin_mm:g}，"
                         f"内角 R{q.root_radius_mm:g}。")
        elif q.strip:
            notes.append(f"靠原座面两长边倒角 C{q.strip.bevel_mm:g}，窄面朝座。")
        sheet = DrawingSpec(model=part.name, sheet="A3", projection="first_angle", sections="none",
                            scale="auto", views=[dict(type=v) for v in ("front", "top", "left", "iso")],
                            title_block=dict(designer="AI", revision=q.revision, Quantity=str(count)),
                            notes=notes)
        return dict(part=part.model_dump(mode="json"), drawing=sheet.for_ai().planning_payload(),
                    rules=summarize(check_part(resolve_part(part))))

    return dict(plate=output(plate, qty), spacer=output(spacer, qty if q.strip else qty*len(anchors)))


def plan_inline_mount(request):
    q = InlineMount.model_validate(request)
    first = q.sites[0]
    pitch, edge = q.hole_pitch_mm, q.margin_mm
    x = (first.near_mm[0]+first.far_mm[0])/2
    y = first.near_mm[1]+q.axis_to_row_mm
    height = first.near_mm[2]+q.axis_to_face_mm
    contact_width = q.strip.width_mm-2*q.strip.bevel_mm if q.strip else q.spacer_od_mm
    issues, sites = [], []
    for s in q.sites:
        dx, dy, dz = (b-a for a, b in zip(s.near_mm, s.far_mm))
        if math.dist((dx, dy, dz), (-q.body_length_mm, 0, 0)) > EPS:
            issues.append(s.occurrence+":port_axis_or_span")
        if contact_width > s.bearing_limit_mm:
            issues.append(s.occurrence+":spacer_overhang")
        if (len(first.anchor_x_mm) != len(s.anchor_x_mm) or math.dist(s.anchor_x_mm, first.anchor_x_mm) > EPS
                or math.dist(s.near_mm, first.near_mm) > EPS or math.dist(s.far_mm, first.far_mm) > EPS):
            issues.append(s.occurrence+":different_layout")
        grip = s.existing_grip_mm + height + q.thickness_mm
        low = grip + q.stack_error_mm + q.min_engagement_mm
        high = grip - q.stack_error_mm + q.max_penetration_mm
        sites.append(dict(occurrence=s.occurrence, grip_mm=grip, length_window_mm=[low, high],
                          radial_support_reserve_mm=(s.bearing_limit_mm-contact_width)/2))
    offsets = first.anchor_x_mm
    lands = dict(edge=edge-max(q.anchor_clearance_mm, q.valve_clearance_mm)/2,
                 valve_web=pitch-q.valve_clearance_mm,
                 spacer_wall=(q.spacer_od_mm-q.anchor_clearance_mm)/2,
                 foot_support=edge-q.spacer_od_mm/2,
                 between_spacers=min(b-a for a, b in zip(offsets, offsets[1:]))-q.spacer_od_mm,
                 inside_corner=-x-pitch/2-edge-q.root_radius_mm-q.spacer_od_mm/2,
                 arm_rise=y-edge-q.root_radius_mm-q.valve_clearance_mm/2)
    spacing = min(b-a for a, b in zip(offsets, offsets[1:]))
    strip_margins = None
    if q.strip:
        corner = -x-pitch/2-edge-q.root_radius_mm
        strip_margins = strip_lands(q, height, spacing, corner)
        issues.extend(k for k, v in strip_margins.items() if v < 0)
        lands = dict(edge=edge-max(q.valve_clearance_mm, q.strip.plate_bore_mm)/2,
                     valve_web=lands["valve_web"], arm_rise=lands["arm_rise"],
                     foot_wall=(contact_width-q.anchor_clearance_mm)/2)
    issues.extend(k for k, v in lands.items() if v < q.min_wall_mm)
    if height <= EPS:
        issues.append("nonpositive_spacer")
    if pitch+q.valve_clearance_mm >= q.body_length_mm:
        issues.append("valve_row_outside_body")
    candidates = [l for l in sorted(set(q.screw_lengths_mm))
                  if all(s["length_window_mm"][0] <= l <= s["length_window_mm"][1] for s in sites)]
    anchors = screen_anchors(q, sites, spacing)
    if anchors:
        candidates = [l for l in candidates if any(s.length_mm == l and s.code in anchors["shared_codes"]
                                                   for s in q.anchor.options)]
        anchors["shared_codes"] = [s.code for s in q.anchor.options
                                   if s.code in anchors["shared_codes"] and s.length_mm in candidates]
    if not candidates:
        issues.append("no_shared_anchor_length")
    specs = None
    if not issues:
        specs = _specs(q, x, y, height, len(sites))
        if any(v["rules"]["errors"] for v in specs.values()):
            issues.append("part_rules")
            specs = None
    if anchors and issues:
        anchors["shared_codes"] = []
    # The blank's outside edges do not describe the chamfered contact face.
    land = min(contact_width, 2*q.strip.end_mm) if q.strip else contact_width
    wall = (land-q.anchor_clearance_mm)/2
    screen = hole_edge_screen_mm(q.anchor_clearance_mm)
    support = dict(width_mm=contact_width, wall_mm=wall, edge_screen_mm=screen,
                   below_edge_screen=wall < screen, strength_verified=False)
    return dict(status="hold", issues=issues, station_checks=sites, inputs=q.model_dump(mode="json"),
                strip_margins_mm=strip_margins, anchor_screen=anchors, support_face=support,
                shared_lengths_mm=candidates if not issues else [], valve_center_mm=[x, y],
                spacer_height_mm=height, lands_mm=lands, specs=specs,
                pending=["valve_mount_face_and_symmetry", "anchor_thread_limits_and_preload",
                         "strength_and_vibration", "tool_access_and_motion", "pressure_and_speed", "cost_and_finish"]
                + (["support_face_below_edge_screen"] if wall < screen else []),
                production_release=False, purchase_authorized=False, motion_authorized=False)
