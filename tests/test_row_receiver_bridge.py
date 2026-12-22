from copy import deepcopy
from types import SimpleNamespace

import pytest

from cadmcp.receiver_bridge import ReceiverBridge, bridge_layout


def _bridge(**options):
    args = dict(basis="synthetic", assembly_no="BA", shoe_no="BA1", post_no="BA2", arm_no="BA3",
                material="AL6061", density_upper_kg_m3=2780, hardware_upper_kg=.23,
                slide_thread="M3", slide_pitch_xy_mm=[24, 38], post_thread="M4", post_pitch_mm=18,
                post_width_mm=32, post_thickness_mm=18, thread_depth_mm=11, pilot_depth_mm=15,
                shoe_width_mm=40, shoe_thickness_mm=11, arm_width_mm=36, arm_thickness_mm=13,
                reach_step_mm=4, edge_margin_mm=9, tool_radius_mm=4.5, gap_mm=3.5, post_offset_mm=42,
                below_increment_mm=5, max_below_mm=22)
    return ReceiverBridge(**{**args, **options})


def _layout(spec, leg=1, *, mass=1.1, width=48):
    cfg = SimpleNamespace(bridge=spec, stroke_mm=380, nose_mm=120, below_mm=10, height_mm=58, carriage_top_mm=53, additional_upper_kg=mass)
    report = dict(board=dict(width_mm=315),
        product_row=dict(selected=0, options=[dict(rest=dict(rotation_deg=0, passages_xy_mm=[[0, -18], [0, 18]]))]),
        drive=dict(traverse=dict(transfer=dict(handoff=dict(stack_base_z_mm=-153)))))
    times = [dict(stop=dict(insert=dict(overrun_mm=v))) for v in (0, 7)]
    return bridge_layout(cfg, SimpleNamespace(width_mm=width, cells=2), report, [dict(pick_path=dict(gap_mm=.4))],
                         leg*305, 11, times)


def test_bridge_uses_worst_insert_and_strict_head_reserve():
    plan = _layout(_bridge())
    assert not plan["issues"] and not plan["installation_verified"]
    assert plan["initial_head_gap_mm"] == pytest.approx(.6)
    assert plan["required_below_exclusive_mm"] == pytest.approx(12.9)
    assert plan["applied_below_mm"] == 15 and plan["post_size_mm"] == [32,18,138]
    assert plan["reach_mm"] == 180 and plan["post_edge_gap_mm"] == 6.5
    assert _layout(_bridge(below_increment_mm=1.4))["applied_below_mm"] == pytest.approx(14.2)
    reverse = _layout(_bridge(), -1)
    for key in ("post_y_mm", "arm_y_mm", "shoe_y_mm", "slide_offset_y_mm"):
        assert reverse[key] == -plan[key]
    assert "bridge_drop_limit" in _layout(_bridge(max_below_mm=14.5))["issues"]
    assert "bridge_interface" in _layout(_bridge(post_offset_mm=31))["issues"]
    assert "bridge_mass_budget" in _layout(_bridge(), mass=.75)["issues"]
    assert "bridge_width" in _layout(_bridge(), width=39)["issues"]
    with pytest.raises(ValueError):
        _bridge(below_increment_mm=None)
    with pytest.raises(ValueError):
        _bridge(pilot_depth_mm=11)


@pytest.mark.parametrize("sign", [1, -1])
def test_bridge_native_replay_catches_flip_and_same_size_undrilled_stock(tmp_path, sign):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    from cadmcp.ir.assembly_resolve import apply, matmul, rotate_xyz, translate
    from cadmcp.opposed_pilots import opposed_solid
    from cadmcp.receiver_bridge import BridgeCapture, bridge_jobs, check_bridge, plate_reference

    spec = _bridge()
    h = _layout(spec, sign)
    request = SimpleNamespace(project="trial", revision="X", board=SimpleNamespace(
        product_row=SimpleNamespace(rest=SimpleNamespace(passage_mm=9))))
    original = dict(part=dict(name="StationRest", part_no="R1"), drawing=dict(title_block={}))
    plan = bridge_jobs(request, dict(jobs=[original]), spec, h)
    assert not original["drawing"]["title_block"]
    shoe, post, arm, tray = plan["jobs"]
    assert all(j["drawing"]["title_block"]["designer"] == "AI" for j in plan["jobs"])
    assert shoe["drawing"]["part_left_reserve_mm"] >= 65
    rest = BRepPrimAPI_MakeBox(gp_Pnt(-26,-45,0),52,90,11).Solid()
    shapes = dict(BridgeShoe=plate_reference(shoe["part"]), BridgeArm=plate_reference(arm["part"]),
                  BridgePost=opposed_solid(138,32,18,18,3.3,15,118), StationRest=rest)
    root = str(tmp_path/"ReceiverBridge.SLDASM")
    snapshot = dict(ok=True, configuration="A", suppressed=[], native_sha256={root:"0"*64},
                    native=[dict(path=[], definition=root+"|A")], locations=[])
    sources, frames = {}, {}
    for i, item in enumerate(plan["assembly"]["components"], 1):
        key = item["id"]
        pos = item["place"]
        frame = frames[key] = matmul(translate(*pos["offset"]),rotate_xyz(*pos["rotate"]))
        native = str(tmp_path/(key+".SLDPRT"))
        link = dict(path=[key+"-1"], definition=native+"|B")
        snapshot["native"].append(link)
        snapshot["locations"].append(dict(link, matrix_mm=frame))
        snapshot["native_sha256"][native] = str(i)*64
        sources[key] = dict(native_sha256=str(i)*64, configuration="B", file=key+".step", sha256="a"*64)
    # The post holes must coincide after turning the shoe upside down.
    for key, job, index, height in (("BridgeShoe",shoe,1,11), ("BridgeArm",arm,0,149)):
        for x,y in job["part"]["features"][index]["positions"]:
            assert apply(frames[key], [x,y,0]) == pytest.approx([x,sign*180,height])
    capture = BridgeCapture(structure="test.json", structure_sha256="b"*64,
                            assembly_sha256="0"*64, configuration="A", parts=sources)
    ok = check_bridge(plan, capture, snapshot, shapes, rest, tool_radius_mm=4.5)
    access = ok["slide_access"]
    assert access["clear_before_arm"] and not access["clear_when_complete"]
    assert len(access["holes"]) == 4 and all("BridgeArm" in h["blocked_by"] for h in access["holes"])
    blocked = check_bridge(plan, capture, snapshot, shapes, rest, tool_radius_mm=16)
    assert not blocked["matched"] and "slide_installation_blocked" in blocked["issues"]
    assert ok["matched"] and len(ok["pairs"]) == 6
    shifted = deepcopy(snapshot)
    shifted["locations"][0]["matrix_mm"][1][3] += .04
    assert "BridgeShoe_pose" in check_bridge(plan,capture,shifted,shapes,rest)["issues"]
    wrong = dict(shapes, BridgeArm=BRepPrimAPI_MakeBox(gp_Pnt(-18,-112.5,0),36,225,13).Solid())
    assert "BridgeArm_shape" in check_bridge(plan,capture,snapshot,wrong,rest)["issues"]


def test_bottom_installation_pitch_is_measured_on_exposed_face():
    from cadmcp.detailing import _layout, install_dims
    from cadmcp.ir import DrawingSpec
    from cadmcp.ir.assembly_resolve import rotate_xyz
    from cadmcp.ir.resolve import Box

    sheet = DrawingSpec(model="Bridge", views=[dict(type=k) for k in ("front", "bottom", "left", "iso")])
    b = Box(-26, 26, -45, 198, 0, 172)
    _, _, views = _layout(b, sheet, None, "A2", kind="assembly", frame_left_mm=25)
    holes = dict(label="4×Φ3.4", dia=3.4, pts=[(x, y, 11) for x in (-12, 12) for y in (-161, -123)])
    source = SimpleNamespace(install_holes=[holes], part_no="Shoe")
    plate = SimpleNamespace(source=source, world_bbox=b, transform=rotate_xyz(180, 0, 0))
    dims, note = install_dims(SimpleNamespace(instances=[plate], bbox=b), views)
    assert [(d.view, d.ref, d.value) for d in dims] == [("bottom", "install_x", 24), ("bottom", "install_y", 38)]
    assert "仰视图" in note and "孔距 24×38" in note
    holes["pts"] = [(x, y, 11) for x in (-12, 12) for y in (-161, -123, -35, 3)]
    holes["label"] = "8×Φ3.4"
    dims, note = install_dims(SimpleNamespace(instances=[plate], bbox=b), views)
    assert [d.value for d in dims] == [24, 164]
    assert "孔心跨度 24×164" in note and "孔距" not in note


def _moments(**updates):
    data = dict(basis="synthetic", reference_mm=[0, 0, -46], static_nm=[16, 29, 21], dynamic_nm=[6, 11, 8],
                interaction="sum_absolute_ratios", span_limit_mm=[162]*3, error_mm=.4, lift_acceleration_mm_s2=900,
                factor=1.4, attachments_upper_kg=.27, attachment_extent_mm=[19, 142, 160],
                drag_n=0, drag_at_mm=[0, 0, 170])
    return {**data, **updates}


def test_moments_use_y_travel_and_peak_stop_not_static_capacity():
    from cadmcp.receiver_moments import ReceiverMoments, _blank_arm, _case, _station, _term

    assert _blank_arm(-6, 9, 0) == pytest.approx(3.9)
    assert _blank_arm(-6, 9, 11) == 9.5
    spec = ReceiverMoments(**_moments(reference_mm=[0, 0, 0], error_mm=0, factor=1,
                                     drag_n=3, drag_at_mm=[7, 0, -12], dynamic_nm=[2.15, 20, 20]))
    point = _term(spec, "mass", 2, [-14, -90, 105], [14, 90, 135], center=[-14, -90, 120])
    assert point["first_bound_kg_mm"] == [28, 180, 240]
    case = _case(spec, [28, 180, 240], 10, 1800)
    assert case["bound_nm"] == pytest.approx([2.268, .28, .0714])
    cycle = SimpleNamespace(acceleration_mm_s2=400, stop_acceleration_mm_s2=1800)
    station = _station(spec, cycle, 10, 1, "A", [point])
    assert station["issues"] == ["receiver_moment_stop"]
    assert station["cases"]["lift"]["bound_nm"] == pytest.approx([1.998, .3052, .021])


def test_catalog_payload_does_not_prove_thrust_against_drag():
    from decimal import Decimal
    from cadmcp.receiver_bank import ReceiverRating, screen_ratings

    def rating(force):
        return ReceiverRating(basis="test", min_speed_mm_s=1, speed_mm_s=700, acceleration_mm_s2=1800,
                              payload_kg=8, external_force_n=force)
    catalog = SimpleNamespace(bridge=_bridge(moments=_moments(drag_n=4)),
                              ratings={"unknown": rating(None), "below": rating(9.379), "equal": rating(9.38)})
    cycle = SimpleNamespace(acceleration_mm_s2=450, stop_acceleration_mm_s2=900, speed_mm_s=350,
                            stop=SimpleNamespace(forward_acceleration_mm_s2=450, delay_ms=16))
    checks = screen_ratings(catalog, cycle, 260, Decimal(3))
    assert checks["eligible"] == ["equal"]
    assert checks["candidates"]["unknown"]["issues"] == ["external_force_unverified"]
    assert checks["candidates"]["below"]["issues"] == ["external_force"]


@pytest.mark.parametrize("sign", [-1, 1])
def test_tandem_requires_effective_stroke_and_both_reversed_mounting_groups(sign, monkeypatch):
    from cadmcp.receiver_bridge import bridge_jobs
    from cadmcp.receiver_moments import screen_receiver_moments

    tandem = dict(nominal_stroke_mm=500, center_pitch_mm=120, platform_length_mm=46)
    with pytest.raises(ValueError, match="independent moment"):
        _bridge(tandem=tandem)
    spec = _bridge(tandem=tandem, post_offset_mm=98, moments=_moments(reference_y_error_mm=60))
    with pytest.raises(ValueError, match="effective stroke"):
        _layout(_bridge(tandem=dict(tandem, nominal_stroke_mm=380), moments=_moments()))
    h = _layout(spec, sign)
    assert h["shoe_size_mm"] == [40, 204, 11] and not h["issues"]
    request = SimpleNamespace(project="trial", revision="X", board=SimpleNamespace(
        product_row=SimpleNamespace(rest=SimpleNamespace(passage_mm=9))))
    rest = dict(part=dict(name="StationRest", part_no="R1"), drawing=dict(title_block={}))
    plan = bridge_jobs(request, dict(jobs=[rest]), spec, h)
    holes = plan["jobs"][0]["part"]["features"][0]["positions"]
    assert len(holes) == 8
    assert {(x, h["shoe_y_mm"]-y) for x,y in holes} == {
        (x, sign*center+dy) for center in (22,142) for x in (-12,12) for dy in (-19,19)}
    assert "120" in plan["assembly_drawing"]["notes"][-1]
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from cadmcp import handoff_sweep

    bodies = dict(Receiver=BRepPrimAPI_MakeBox(gp_Pnt(23, -45, -11), 52, 90, 11).Solid(),
                  Load1_0=BRepPrimAPI_MakeBox(gp_Pnt(42, -132, 0), 14, 264, 52).Solid())
    monkeypatch.setattr(handoff_sweep, "_placed", lambda *args: ({}, bodies))
    cycle = SimpleNamespace(center_error_mm=.4, factor=1.4, acceleration_mm_s2=550, stop_acceleration_mm_s2=650)
    trial = SimpleNamespace(pick=SimpleNamespace(cycle=cycle), occupancy=["A"])
    cfg = SimpleNamespace(bridge=spec, additional_upper_kg=1.05)

    def study():
        return screen_receiver_moments(cfg, h, trial, [{"active": 1}], None, {"A": .41}, {"upper_kg": .07}, 9.81)

    result = study()
    assert result["required_y_half_span_mm"] == pytest.approx(165.4) and result["possible_slide_y_mm"] is None
    assert result["issues"] == ["receiver_extent_y", "receiver_extent_z"]
    work = result["stations"][0]["parts"][-1]
    assert work["center_mm"] == pytest.approx([0, -sign*82, 199])
    spec.moments.span_limit_mm = (430, 430, 430)
    assert not study()["issues"]
    spec.moments.attachments_upper_kg = .31
    assert "receiver_attachment_budget" in study()["issues"]
    spec.moments.reference_y_error_mm = 59
    with pytest.raises(ValueError, match="both carriage"):
        study()


def _pair(**updates):
    req = dict(basis="test only", thread="M4", driver_radius_mm=3.2, driver_reach_mm=28,
               head_diameter_mm=7, head_height_mm=4, radial_allowance_mm=.12,
               recess_allowance_mm=.15, min_head_cover_mm=.2, min_web_mm=4.4, grip_error_mm=.12,
               thread_depth_error_mm=.12, pilot_depth_error_mm=.18, tap_entry_loss_mm=.4,
               tap_end_loss_mm=.6, min_overlap_mm=7.2, min_tip_reserve_mm=.7,
               seats=[dict(depth_mm=d, pair_cost=c) for d, c in [(4.5, .5), (6, .7), (6.8, .15)]],
               options=[dict(code=f"S{n}", length_mm=n, length_error_mm=.15,
                             full_start_mm=1.8, tip_loss_mm=.6, root_mm=4.15, unit_cost=c, pack_size=8)
                        for n, c in [(14, .18), (16, .45), (25, .3)]])
    return {**req, **updates}


def test_post_pair_mixed_ends_geometry_then_pack_economics():
    from cadmcp.post_screws import select_post_screws

    req = _pair()
    layout = dict(shoe_size_mm=[42, 190, 11], arm_size_mm=[34, 230, 16])

    def run():
        return select_post_screws(_bridge(post_screws=req), layout, 6)
    report = run()
    assert report["seats"][0]["options"][0]["issues"] == ["insufficient_overlap"]
    assert report["seats"][2]["options"][0]["issues"] == ["thin_web"]
    pair = report["selected"]
    assert pair["depth_mm"] == 6 and pair["bottom"]["overlap_mm"] == 7.73
    assert pair["top"]["projection_mm"] == [8.73, 9.27]
    assert pair["top_in_bottom"]["straight_reserve_mm"] == -5.45
    assert pair["bottom_in_top"]["overlap_mm"] == 0
    assert pair["total_variable_cost"] == 11.88
    assert all(r["required"] == 12 and r["surplus"] == 4 for r in pair["supply"])
    assert not report["strength_verified"] and not report["purchase_authorized"]
    req["options"][0]["pack_size"] = 90
    assert run()["selected"]["depth_mm"] == 4.5
    req["options"][0].update(pack_size=8, available_packs=1)
    assert run()["selected"]["bottom"]["code"] == "S16"
    req["options"][2]["available_packs"] = 1
    assert run()["selected"] is None and run()["stock_rejections"] == 2


def test_same_code_top_and_bottom_merges_before_rounding():
    from cadmcp.post_screws import select_post_screws

    spec = _bridge(post_screws=_pair())
    layout = dict(shoe_size_mm=[42, 190, 11], arm_size_mm=[34, 230, 5])
    pair = select_post_screws(spec, layout, 1)["selected"]
    assert not pair["separate_bins"]
    supply, = pair["supply"]
    assert supply["required"] == 4 and supply["packs"] == 1


@pytest.mark.parametrize("changes,issue", [
    (dict(driver_reach_mm=.25), "driver_reach"), (dict(driver_radius_mm=4.1), "driver_wall"),
    (dict(min_head_cover_mm=2.1), "head_cover"), (dict(min_tip_reserve_mm=4.2), "thread_reserve"),
    (dict(pilot_depth_error_mm=4.2), "thread_beyond_pilot")])
def test_post_pair_no_fit_has_no_geometry_choice(changes, issue):
    spec = _bridge(post_screws=_pair(**changes), arm_thickness_mm=16)
    h = _layout(spec)
    assert h["issues"] == ["no_post_screw_pair"]
    assert not h["post_screws"]["selected"]
    assert issue in h["post_screws"]["seats"][1]["options"][0]["issues"]


def test_post_pair_distinct_codes_and_sweep_compatibility():
    for changes in (dict(head_height_mm=4.6), dict(thread="M5"), dict(head_diameter_mm=7.9)):
        with pytest.raises(ValueError):
            _bridge(post_screws=_pair(**changes))
    for changes in (dict(code="s14"), dict(root_mm=None), dict(unit_cost=None), dict(pack_size=0)):
        req = _pair()
        req["options"][1].update(changes)
        with pytest.raises(ValueError):
            _bridge(post_screws=req)


@pytest.mark.parametrize("sign", [-1, 1])
def test_changed_seat_is_inverted_but_top_passage_unchanged(sign):
    from cadmcp.receiver_bridge import bridge_jobs
    spec = _bridge(post_screws=_pair(), arm_thickness_mm=16)
    h = _layout(spec, sign)
    request = SimpleNamespace(project="trial", revision="X", board=SimpleNamespace(
        product_row=SimpleNamespace(rest=SimpleNamespace(passage_mm=9))))
    tray = dict(part=dict(name="StationRest", part_no="R1"), drawing=dict(title_block={}))
    plan = bridge_jobs(request, dict(jobs=[tray]), spec, h)
    shoe, _, arm, _ = plan["jobs"]
    assert shoe["part"]["features"][1]["counterbore"]["depth"] == 6
    assert arm["part"]["features"][0]["counterbore"] is None
    notes = plan["assembly_drawing"]["notes"]
    assert any("底板端长14" in line and "悬臂端长25" in line for line in notes)


def test_measured_post_walls_and_driver_only_obstacle(monkeypatch):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from cadmcp.ir.assembly_resolve import translate
    from cadmcp.learn import step_scene
    from cadmcp.post_screws import inspect_post_stack

    spec = _bridge(post_screws=_pair(), arm_thickness_mm=16)
    selected = _layout(spec)["post_screws"]["selected"]
    parts = {k: ([], []) for k in ("BridgeShoe", "BridgePost", "BridgeArm")}

    def cylinder(key, x, start, end, radius):
        rings, walls = parts[key]
        n = len(rings)
        for a, b in ((0, 1), (1, 0)):
            rings.append(((x, 0, (start, end)[a]), (0, 0, 1), radius))
            walls.append(dict(edges=(n+a,), opposite=(n+b,), length_mm=end-start))

    rings, walls = parts["BridgePost"]
    for x in (-9, 9):
        for z, direction in ((11, 1), (146, -1)):
            rim = (x, 0, z)
            rings.append((rim, (0, 0, 1), 1.65))
            walls.append(dict(pilot=dict(rim_center_mm=rim, inward=(0, 0, direction), straight_depth_mm=15)))
        cylinder("BridgeShoe", x, 0, 6, 4)
        cylinder("BridgeShoe", x, 6, 11, 2.25)
        cylinder("BridgeArm", x, 146, 162, 2.25)
    monkeypatch.setattr(step_scene, "_local_geometry", parts.__getitem__)
    frames = {k: translate(0, 0, 0) for k in parts}

    def inspect(bodies):
        return inspect_post_stack({k: k for k in parts}, frames, bodies, spec, selected)
    result = inspect({})
    assert result["matched"] and not result["thread_verified"]
    assert sorted(r["grip_mm"] for r in result["sites"]) == pytest.approx([5, 5, 16, 16])
    obstacle = BRepPrimAPI_MakeBox(gp_Pnt(8, -1, 200), 2, 2, 4).Solid()
    result = inspect({"stop": obstacle})
    assert not result["matched"]
    assert [s["blocked"] for s in result["sites"] if s["blocked"]] == [[["driver", "stop"]]]
    parts["BridgeShoe"][1][0]["opposite"] = ()
    with pytest.raises(ValueError):
        inspect({})


def _socket_trial(sign, **pattern):
    from cadmcp.receiver_bridge import bridge_jobs

    spec = _bridge(post_screws=_pair(solid=dict(material="S45C", across_flats_mm=3, depth_mm=2.3)),
                   arm_thickness_mm=16, **pattern)
    layout = _layout(spec, sign)
    request = SimpleNamespace(project="test", revision="X", board=SimpleNamespace(
        product_row=SimpleNamespace(rest=SimpleNamespace(passage_mm=9))))
    tray = dict(part=dict(name="StationRest", part_no="R1"), drawing=dict(title_block={}))
    plan = bridge_jobs(request, dict(jobs=[tray]), spec, layout)
    return plan, spec, layout


@pytest.mark.parametrize("sign", [-1, 1])
def test_socket_trial_four_occurrences_two_files_and_exact_regions(sign):
    import math
    pytest.importorskip("OCP")
    from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
    from cadmcp.learn.step_pair import _mounted
    from cadmcp.opposed_pilots import opposed_solid
    from cadmcp.post_trial import socket_reference, post_contacts

    plan, spec, layout = _socket_trial(sign)
    by_name = {p["name"]: p for p in plan["standard_parts"]}
    assert len(by_name) == 2 and all(p["category"] == "standard" for p in by_name.values())
    assert not plan["purchase_authorized"] and plan["nominal_threads"]
    placed, frames, fasteners, names = {}, {}, {}, {}
    for item in plan["assembly"]["components"]:
        key, pos = item["id"], item["place"]
        frame = frames[key] = matmul(translate(*pos["offset"]), rotate_xyz(*pos["rotate"]))
        names[key] = f"native-{key}"
        if key == "BridgePost":
            placed[key] = _mounted(opposed_solid(135, 32, 18, 18, 3.3, 15, 118), frame[:3])
        elif item["source"][5:] in by_name:
            fasteners[key] = by_name[item["source"][5:]]
            placed[key] = _mounted(socket_reference(fasteners[key]), frame[:3])
    assert len(fasteners) == 4
    selected = layout["post_screws"]["selected"]
    sites, hits = [], []
    for end, prefix, entry, seat, reach, direction in (
            ("bottom", "BaseBolt", 11., 6., 9., 1), ("top", "ArmBolt", 146., 162., 9., -1)):
        for i, x in enumerate((-9, 9), 1):
            y = sign*180.
            sites.append(dict(end=end, entry_mm=(x, y, entry), seat_mm=(x, y, seat),
                              grip_mm=abs(seat-entry), straight_pilot_mm=15))
            lo, hi = sorted([entry, entry+direction*reach])
            hits.append(dict(components=[names["BridgePost"], names[prefix+str(i)]],
                             volume_mm3=math.pi*(4-1.65**2)*reach,
                             location=dict(centroid_mm=[x, y, (lo+hi)/2],
                                           body_box_mm=[x-2, y-2, lo, x+2, y+2, hi])))
    report = dict(ok=True, method="exact", count=4, interferences=hits, unconfirmed_interferences=[])

    def verify():
        return post_contacts(dict(sites=sites), spec.post_screws, selected, frames, names, fasteners, placed, report)

    result = verify()
    assert not result["issues"] and result["native"]["consistent"] == 4
    assert not result["thread_verified"] and not result["production_release"]
    if sign == 1:
        hits[0]["location"], hits[1]["location"] = hits[1]["location"], hits[0]["location"]
        assert verify()["issues"] == ["post_native_interference"]
    else:
        hits.append(deepcopy(hits[0]))
        report["count"] += 1
        assert verify()["issues"] == ["post_native_interference"]


def test_socket_rejects_breakout():
    for flats, depth in ((6.3, 2), (3, 4.2)):
        with pytest.raises(ValueError, match="socket"):
            _bridge(post_screws=_pair(solid=dict(material="S45C", across_flats_mm=flats, depth_mm=depth)))


def test_socket_heads_expand_attachment_limits_and_mass_precedes_cost():
    from cadmcp.receiver_moments import _attachment_bounds
    for sign in (-1, 1):
        _, spec, layout = _socket_trial(sign)
        assert _attachment_bounds(spec, layout, [1, 1, 150]) == pytest.approx([12.62, 45.62, 166.15])
        assert _attachment_bounds(spec, layout, [20, 95, 180]) == [20, 95, 180]
        assert layout["post_screws"]["selected"]["nominal_blank_kg"] > .012
        rejected = _layout(spec.model_copy(update={"hardware_upper_kg": .011}), sign)
        assert rejected["post_screws"]["weight_rejections"] > 0
        assert rejected["post_screws"]["selected"] is None


@pytest.mark.parametrize("sign", [-1, 1])
def test_rectangular_post_seats_and_screws_in_both_directions(sign):
    plan, spec, layout = _socket_trial(sign, post_width_mm=26, post_thickness_mm=24,
                                       post_pitch_mm=14, post_row_pitch_mm=12)
    assert not layout["issues"]
    for prefix in ("BaseBolt", "ArmBolt"):
        sites = [tuple(c["place"]["offset"][:2]) for c in plan["assembly"]["components"]
                 if c["id"].startswith(prefix)]
        assert sorted(sites) == [(x, sign*180+y) for x in (-7, 7) for y in (-6, 6)]
    post = next(j["part"] for j in plan["jobs"] if j["part"]["name"] == "BridgePost")
    assert post["parameters"]["RowPitch"] == 12
    assert [len(f["positions"]) for f in post["features"]] == [4, 4]
    assert "bridge_post_rows" in _layout(_bridge(post_row_pitch_mm=7), sign)["issues"]


def _process(name, end, code, grip, depth, lo, hi, cost):
    return dict(name=name, end=end, screw_code=code, grip_mm=grip, seat_depth_mm=depth,
                basis="synthetic", installed_min_N=lo, installed_max_N=hi, loss_max_N=60, gain_max_N=25,
                friction_min=.14, screw_allowable_N=1200, thread_allowable_N=1000,
                required_overlap_mm=7, seat_allowable_N=950, process_cost=cost)


def test_post_groups_screen_before_cost_and_require_exact_process():
    from cadmcp.post_preload import joint_envelopes
    from cadmcp.post_screws import select_post_screws

    preload = dict(basis="synthetic", evidence="trial", residual_min_N=120, opening_factor=1.3, processes=[
        _process("low", "bottom", "S14", 5, 6, 80, 110, .02),
        _process("high", "bottom", "S14", 5, 6, 850, 930, .03),
        _process("base", "bottom", "S14", 5, 6, 450, 560, .12),
        _process("arm", "top", "S25", 16, 0, 450, 560, .12)])
    req = _pair(preload=preload)
    with pytest.raises(ValueError, match="requires station loads"):
        _bridge(post_screws=req)
    spec = _bridge(post_screws=req, moments=_moments(factor=1, error_mm=0, lift_acceleration_mm_s2=0),
                   post_width_mm=26, post_thickness_mm=24, post_pitch_mm=14, post_row_pitch_mm=12)
    parts = [dict(name=name, upper_kg=.25, center_mm=[7, 28, 150])
             for name in ("arm", "post", "work", "tray", "attachments")]
    parts[-1].update(center_mm=None, bounds_mm=[[-7, 0, 150], [7, 28, 150]])
    h = dict(shoe_size_mm=[40, 200, 11], arm_size_mm=[36, 232, 16], post_size_mm=[26, 24, 134],
             slide_offset_y_mm=22, post_y_mm=36,
             moments=dict(stations=[dict(station=1, product="A", parts=parts)]))
    cycle = SimpleNamespace(acceleration_mm_s2=600, stop_acceleration_mm_s2=1200)
    loads = joint_envelopes(spec, h, cycle, 10)
    low = loads["groups"]["bottom"]["cases"][0]
    assert low["bound_Nmm"] == pytest.approx([383.5, 87.5, 10.5])
    assert low["opening_N"] == pytest.approx(1.3*(3.125+383.5/24+87.5/28))
    assert low["transverse_N"] == pytest.approx(.375+5.25/340**.5)
    assert loads["groups"]["top"]["cases"][0]["bound_Nmm"] == pytest.approx([146, 70, 8.4])

    def run():
        return select_post_screws(spec, h, 5, envelope=loads)
    choice = run()["selected"]
    assert choice["quantity_per_end"] == 4 and choice["assembly_cost"] == 4.8
    assert choice["total_variable_cost"] == 23.32
    assert all(r["required"] == 20 and r["quantity"] == 24 for r in choice["supply"])
    checks = choice["bottom"]["preload_checks"]
    assert [v["feasible"] for v in checks] == [False, False, True]
    assert choice["bottom"]["process"]["name"] == "base"
    proc = spec.post_screws.preload
    proc.evidence = "documented"
    assert run()["selected"] is None
    proc.evidence = "trial"
    proc.processes[-1].grip_mm = 15
    assert run()["selected"] is None
    spec.post_row_pitch_mm = None
    loads = joint_envelopes(spec, h, cycle, 10)
    assert run()["issues"] == ["post_single_row_moment"]
