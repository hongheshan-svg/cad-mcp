"""Single-start screw motion about +X from the seated pose, with the rod held."""
import math

from .counterhold import _grip_path, _pair_bounds
from .ir import DrawingSpec
from .learn.step_pair import _bounds, _mounted
from .learn.translation import _distance
from .locknut_access import EPS, _blank, _near, _pose, _swing
from .rod_engagement import _evaluate


def turn_limits(holder, swing, g, cases, sensitivity):
    request = holder.turn
    if request.backoff_deg > swing:
        raise ValueError("backoff exceeds screened swing")
    if not all(end and end.readback for end in (holder.low, holder.high)):
        raise ValueError("turn requires both seated counterhold readbacks")
    angle = request.backoff_deg
    travel = g["pitch_mm"]*angle/360
    p = g["projection_mm"]
    data = {}
    issues = []
    low, high = 0., math.inf
    raw_low, raw_high = 0., math.inf
    for name, case in cases.items():
        seated = _evaluate(case, g)["interfaces"]
        # Only the nut changes frame. Its concave overlap before clipping at
        # zero is bounded below by the endpoint values over turn AND error.
        loose = _evaluate(case, dict(g, projection_mm=p+travel))["interfaces"]["nut"]
        nut = min(seated["nut"]["lower_mm"], loose["lower_mm"])
        bounds = dict(sensitivity[name]["bounds_mm"])
        bounds["nut_deep"] -= travel
        # Positive projection moves away from shallow/retract limits and
        # toward the deep, tap-end and extension limits.
        lower = p-min(p, *(v for k, v in bounds.items() if k.endswith(("_shallow", "_retract"))))
        upper = p+min(v for k, v in bounds.items() if k.endswith(("_deep", "_extend")) or k == "tap_end")
        raw_low, raw_high = max(raw_low, lower), min(raw_high, upper)
        low = max(low, lower+case.projection_error_mm)
        high = min(high, upper-case.projection_error_mm)
        limit = min(bounds.values())
        margin = limit-case.projection_error_mm
        if margin < -1e-9:
            issues.append(name+"_turn_engagement")
        elif margin <= 1e-9:
            issues.append(name+"_turn_no_margin")
        data[name] = dict(plate_lower_mm=seated["plate"]["lower_mm"],
                          nut_seated_lower_mm=seated["nut"]["lower_mm"],
                          nut_loose_lower_mm=loose["lower_mm"], nut_minimum_mm=case.minimum_nut_mm,
                          nut_lower_mm=nut, nut_margin_mm=nut-case.minimum_nut_mm,
                          error_limit_at_setting_mm=limit if limit >= 0 else None,
                          error_headroom_mm=margin, projection_error_mm=case.projection_error_mm,
                          limiting_constraints=[k for k, v in bounds.items() if abs(v-limit) <= 1e-9])
    alternative = None
    if raw_low <= raw_high:
        alternative = dict(projection_mm=(raw_low+raw_high)/2,
                           max_common_error_mm=(raw_high-raw_low)/2, requires_new_layout_check=True)
    if low > high:
        issues.append("no_common_turn_setting")
    return dict(basis=request.basis, hand=request.hand, starts=1, pitch_mm=g["pitch_mm"],
                projection_window_mm=[low, high] if low <= high else None,
                uniform_error_trial=alternative,
                projection_mm=p, axial_backoff_mm=travel, delta_angle_deg=(-angle if request.hand == "right" else angle),
                scope="fixed_rod_seated_limits_throughout_backoff_and_return", cases=data, issues=issues, ends={},
                status="hold", production_release=False, thread_verified=False, torque_verified=False,
                motion_authorized=False, human_access_verified=False)


def turn_space(q, access, study, key, scene, nut, turn):
    if not study["trial"]["readback"]:
        raise ValueError("missing paired trial")
    return turn_envelope(q, access, study, getattr(q.counterhold, key), scene, nut, turn)


def turn_envelope(q, access, study, pose, scene, nut, turn):
    """Enclose the whole helix and both straight withdrawals, without sampling poses.

    A full annulus thickened by the axial travel bounds the U gauge. The nut
    rotates and translates rigidly with it, so the earlier jaw fit and radial
    withdrawal relative to the nut still apply. Rod and plate remain fixed.
    """
    from .learn.step_access import _cylinder

    holder = q.counterhold
    travel = turn["axial_backoff_mm"]
    x, y, z = access["axis_mm"]
    loose = (x-travel, y, z)
    angle = pose.nut_deg + turn["delta_angle_deg"]
    mid = (x-travel/2, y, z)
    envelope = q.model_copy(update=dict(thickness_mm=q.thickness_mm+travel))
    neighbors = _near(envelope, mid, scene, access["opening_mm"])
    swing = _swing(envelope, mid, pose.nut_deg, turn["delta_angle_deg"],
                   _blank(envelope, access["opening_mm"]), neighbors)
    issues = ["gauge_envelope"] if swing["status"] != "clear" else []
    withdrawal = _mounted(_blank(q, access["opening_mm"], q.withdrawal_mm), _pose(q, loose, angle)[:3])
    blocked = [k for k, v in scene.items() if _distance(withdrawal, v, (0., 0., 0.))[0] <= q.clearance_mm+EPS]
    if blocked:
        issues.append("loose_withdrawal")

    lo, hi = _bounds(nut)
    radius = math.hypot(max(y-lo[1], hi[1]-y), max(z-lo[2], hi[2]-z))
    bound = _cylinder((x, y, z), (1., 0., 0.), radius, lo[0]-x-travel, hi[0]-x)
    # Rotation preserves X. Require the entire bridge to lie beyond the contact
    # plane. Thread engagement with the rod is handled separately, never waived.
    seat = _bounds(scene["Bridge"])[0][0]-hi[0]
    if abs(seat) > EPS:
        issues.append("seat_plane")
    near = [name for name, obj in scene.items() if name not in ("Rod", "Bridge")
            and _distance(bound, obj, (0., 0., 0.))[0] <= q.clearance_mm+EPS]
    counter = study["axis_mm"]
    separation = x-travel-counter[0]
    if near or lo[0]-travel-counter[0]-holder.thickness_mm/2 <= holder.clearance_mm+EPS:
        issues.append("nut_envelope")
    pair = _pair_bounds(q, holder, separation, pose.rod_deg, pose.nut_deg)
    if min(pair.values()) <= max(q.clearance_mm, holder.clearance_mm)+EPS:
        issues.append("tool_pair")
    boxes = {k: _bounds(v) for k, v in dict(scene, Nut=bound).items()}
    grip = holder.grip_radius_mm
    hands = dict(rod=_grip_path(counter, pose.rod_deg, holder.rod_grip_mm, grip, holder, 0., boxes),
                 swing=_grip_path(access["axis_mm"], pose.nut_deg, holder.nut_grip_mm, grip+travel,
                                  q, abs(turn["delta_angle_deg"]), boxes),
                 loose=_grip_path(loose, angle, holder.nut_grip_mm, grip, q, 0., boxes))
    if any(r["status"] != "clear" for r in hands.values()):
        issues.append("grip_envelope")
    return dict(issues=issues, seated_angle_deg=pose.nut_deg, rod_angle_deg=pose.rod_deg,
                loose_angle_deg=angle % 360, loose_axis_mm=loose, seat_plane_offset_mm=seat,
                gauge_envelope_neighbors=sorted(neighbors), nut_envelope_neighbors=sorted(near),
                gauge_swing=swing, loose_withdrawal_neighbors=sorted(blocked),
                lower_bounds_mm=pair, grips=hands, clearance_proven=not issues,
                scope="nominal_geometry_swept_envelopes_excluding_thread_fit")


def turn_sheet(engagement, revision, turn, key, trial):
    """Show the actual seated assembly. Leave the auxiliary view free to fit beside the BOM."""
    end = turn["ends"][key]
    hand = "右旋" if turn["hand"] == "right" else "左旋"
    angle = abs(turn["delta_angle_deg"])
    note = "实际工具、旋合、止挡及紧固件另验。"
    if any(c["nut_margin_mm"] < -1e-9 for c in turn["cases"].values()):
        note = "不利假设下锁母覆盖不足，实物、止挡及紧固另验。"
    if end["issues"]:
        note = "退转空间未确认，另核实物、旋合、止挡及紧固。"
    return DrawingSpec(
        model=trial["assembly"]["name"], sheet="A2", scale=engagement.drawing_scale, projection="first_angle",
        views=[dict(type=t) for t in ("front", "top", "left", "iso")],
        sections="none", bom_table=True, balloons=True, balloon_view=engagement.balloon_view,
        title_block=dict(designer="AI", revision=revision),
        notes=["仅作双检具空间试装，禁止加工、采购或运行。",
               f"图示锁母贴合，杆端伸入 {turn['projection_mm']:.3f} mm，未施加扭矩。",
               f"反扭与锁母检具分别为 {end['rod_angle_deg']:g} 度和 {end['seated_angle_deg']:g} 度，从 +Y 转向 +Z。",
               f"假设{hand}单线 {engagement.rod_thread}，退转 {angle:g} 度，轴移约 {turn['axial_backoff_mm']:.3f} mm。",
               f"杆端与推板模型重叠 {trial['readback']['drive_bridge_mm3']:.4f} 立方毫米，保留待核。",
               note]).model_dump(mode="json")
