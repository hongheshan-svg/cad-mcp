import math
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from cadmcp.errors import CadError
from cadmcp.detailing import plan_part_drawing
from cadmcp.ir import PartSpec, DrawingSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.rest_slide import SlideTrial, plan_slide, block_pattern, _arm
from cadmcp.station_support import _head_job


def source(name, digit):
    return dict(native=name+".SLDPRT", native_sha256=digit*64, configuration="Default",
                step=name+".step", sha256=digit*64)


def study(**changes):
    return SlideTrial(**{**dict(basis="test", block=source("Block", "1"), rail=source("Rail", "2"),
                               arm_model="Arm", arm_no="EX01", plate_model="Plate", plate_no="EX02",
                               rear_faces_mm=[39, 33.5, 29], joint_pitches_mm=[7.2, 8.6, 10], plate_height_mm=35,
                               plate_thickness_mm=9.8, minimum_web_mm=1.8, rear_gap_mm=7, rail_top_mm=39,
                               end_reserve_mm=6.5), **changes})


def design():
    points = [[-11, -2.5], [11, -2.5]]
    head, _ = _head_job("test", SimpleNamespace(model="Head", part_no="H", title="test", material="AL6061",
                                                tip_diameter_mm=6.4, stock_edge_mm=3.5, web_thickness_mm=8.5),
                        dict(points_xy_mm=points, tip_height_mm=8.3))
    seat = dict(name="Seat", part_no="S", parameters=dict(Width=42, BaseT=9.5, PadH=4))
    base = dict(name="Raised", title="test", part_no="B", components=[
        dict(id=key, source="part:"+key, place=dict(mode="fixed")) for key in ["Seat", "Head"]])
    trial = dict(model="Head", position_error_mm=.13,
                 travel=dict(lift_error_mm=.35, fixed_gap_mm=1.2, overhead_z_mm=43, keepouts=[]))
    return dict(service_trials=[dict(assembly=base, mount=dict(raised_head_mm=[0, -2.5, 49.5]))],
                guide_screw=dict(part=dict(name="Bolt", part_no="F")), results=[dict(task=dict(model="Seat"))],
                trial_jobs=[dict(part=seat), head], clamp=dict(trial=trial, points_xy_mm=points,
                travel=dict(selected_mm=19), contacts=[dict(head_rx180_translation_mm=[0, -2.5, 17])]))


def test_reverse_through_hole_uses_local_stock():
    head = design()["trial_jobs"][1]["part"]
    arm = _arm(head, study(), -9.5, 39., -2.5, 8.6)
    part = resolve_part(arm)
    assert part.bbox.zmax == 16.8 and part.holes[0].depth == 8.5
    assert head["parameters"]["Width"] == 13.4
    arm.features[-1].counterbore.depth = 9
    with pytest.raises(CadError, match="within the hole depth"):
        resolve_part(arm)


def test_slide_distinct_identifiers():
    with pytest.raises(ValidationError):
        study(plate_model="ARM")
    with pytest.raises(ValidationError):
        study(rail=source("BLOCK", "3"))
    assert plan_slide("test", {}, study(), None, None)["reason"] == "no_raised_pose"


@pytest.fixture(scope="module")
def solids():
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from cadmcp.learn.step_access import _cylinder

    block = BRepPrimAPI_MakeBox(gp_Pnt(-13.5, 3, -17.35), 27, 10, 34.7).Shape()
    for x in (-10, 10):
        for z in (-7.5, 7.5):
            block = BRepAlgoAPI_Cut(block, _cylinder((x, 13, z), (0, -1, 0), 1.5, 0, 6)).Shape()
    rail = BRepPrimAPI_MakeBox(gp_Pnt(-6, 0, -72), 12, 3, 118).Shape()
    return block, rail


def test_slide_positions_and_print_clearances(solids):
    original = design()
    r = plan_slide("test", original, study(), *solids)
    assert r["reason"] == "trial_candidate"
    assert r["joint_options"][0]["rejected_by"] == ["cross_web"]
    assert r["joint_options"][1]["pilot_web_mm"] == pytest.approx(math.hypot(10-8.6/2-1.25, 2)-3)
    assert r["rear_face_mm"] == 39 and r["joint_pitch_mm"] == 8.6
    assert r["end_gaps_mm"] == pytest.approx([52.65, 11.3])
    assert [s["relative_z_mm"] for s in r["rail_samples"]] == pytest.approx([-2, 2.75, 7.5, 12.25, 16.65, 17, 17.35])
    assert not any(r[k] for k in ("production_release", "thread_verified", "actuation_authorized"))
    assert [c["id"] for c in r["assemblies"][0]["components"]] == ["Seat", "Arm", "Plate", "Block", "Rail"]
    assert original == design()
    for job in r["trial_jobs"]:
        spec = DrawingSpec(**job["drawing"])
        assert spec.part_left_reserve_mm >= 25
        plan = plan_part_drawing(spec, resolve_part(PartSpec(**job["part"])))
        overall = next(d for d in plan.dims if d.ref == "overall_x")
        zero = next(d for d in plan.dims if d.view == overall.view and d.kind == "ordinate"
                    and d.axis == "x" and d.value == 0)
        assert overall.extra["sheet_pos"][1] > zero.extra["sheet_pos"][1]
        if spec.model == "Arm":
            tip = next(d.extra["label"] for d in plan.dims if d.ref == "Tip1")
            top = next(v for v in plan.views if v.type == "top")
            assert top.origin_on_sheet[1] + top.size_mm[1]/2 + 6 < tip["text_at"][1] < overall.extra["sheet_pos"][1]-5
            rims = next(d.extra["reverse_rims"] for d in plan.dims if d.ref == "ArmSeats")
            assert [rim["center_mm"][2] for rim in rims] == [8.5, 8.5]
            ordinate = next(d for d in plan.dims if d.kind == "ordinate" and d.axis == "y")
            assert ordinate.extra["sheet_pos"][0] > overall.extra["sheet_pts"][1][0]+12


def test_reject_infeasible_trial(solids):
    base = design()
    with pytest.raises(ValueError, match="four equal"):
        block_pattern(solids[1])
    for args, reason in [({"joint_pitches_mm": [7.2, 10]}, "joint_web"),
                         ({"end_reserve_mm": 12}, "rail_limits"), ({"rear_faces_mm": [33.5]}, "no_rear_space")]:
        r = plan_slide("test", base, study(**args), *solids)
        assert r["reason"] == reason and not r["trial_jobs"] and not r["assemblies"]
    base["clamp"]["trial"]["travel"]["keepouts"] = [dict(name="post", low_mm=[0, 30, 0], high_mm=[5, 40, 5])]
    assert plan_slide("test", base, study(), *solids)["reason"] == "no_rear_space"


def test_rail_obstruction_outside_reference_block(solids):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    block, rail = solids
    stop = BRepPrimAPI_MakeBox(gp_Pnt(-1, 2, 21.5), 2, 3, 1).Shape()
    r = plan_slide("test", design(), study(), block, BRepAlgoAPI_Fuse(rail, stop).Shape())
    assert r["reason"] == "slide_overlap" and r["rail_samples"][-1]["overlap_mm3"] > 0
    assert not r["trial_jobs"]


def fixings(**edits):
    return {**dict(basis="test only", prefix="Fix", part_no="TEST-B", gauge_material="SUS304",
                   gauge_density_kg_m3=7930., major_mm=3., pitch_mm=.5, head_diameter_mm=5.5,
                   head_height_mm=3., head_min_diameter_mm=5.32, socket_flats_mm=2.5, socket_depth_mm=1.3,
                   minimum_bearing_mm=.75, block_min_projection_mm=3.3, block_depth_error_mm=.12,
                   block_seat_depths_mm=[5.15, 4.95], clearances_mm=[3.2, 3.4],
                   thread_depth_error_mm=.15, pilot_depth_error_mm=.25, grip_error_mm=.08,
                   tap_entry_loss_mm=.37, tap_end_loss_mm=.4, radial_allowance_mm=.07,
                   recess_allowance_mm=.14, min_tip_reserve_mm=.28, min_web_mm=1.6, min_head_cover_mm=.25,
                   min_overlap_mm=1.5, options=[dict(code=f"M3x{n}", length_mm=float(n), length_error_mm=.22,
                                                    full_start_mm=1., tip_loss_mm=.65, root_mm=3.1)
                                              for n in (8, 10)]), **edits}


def test_drive_cases_and_height_gate_keep_original_stroke(solids):
    original = design()
    clamp = original["clamp"]
    clamp.update(tip_height_mm=7, statics=dict(bands=[dict(force_n=[2, 3], contained=False),
                                                     dict(force_n=[7, 12], contained=True)]))
    clamp["trial"].update(max_tip_share=.65, basis="test")
    clamp["travel"].update(ceiling_limit_mm=24, minimum_lift_mm=14.5, options=[
        dict(stroke_mm=14, rejected_by=["loading"]), dict(stroke_mm=19, rejected_by=[])])
    blocked = plan_slide("test", original, study(fixings=fixings(), drive_projection_mm=6.75), *solids)
    assert blocked["reason"] == "drive_overhead" and not blocked["assemblies"]
    room = blocked["drive_clearance"]
    assert room["selected_margin_mm"] == -1.75 and room["upper_mm"] == 17.25
    assert [r["rejected_by"] for r in room["trials"]] == [["loading"], ["drive_overhead"]]
    report = plan_slide("test", original, study(fixings=fixings(), drive_projection_mm=3), *solids)
    row, = report["drive_trials"]
    assert len(row["moving_ids"]) == 9 and "Rail" not in row["moving_ids"]
    assert row["force_band_N"] == [7, 12] and len(row["states"]) == 17
    assert row["states"][0]["case"] == row["difference_from"] and not row["states"][0]["external"]
    assert row["states"][1]["external"][0]["at_mm"] == pytest.approx([10.5, -11.13, -54.63])
    assert row["states"][-1]["external"][0]["force_N"] == pytest.approx([7.8, 0, 0])
    assert not report["drive_clearance"]["installation_verified"]
    assert "drive_overhead" not in clamp["travel"]["options"][1]["rejected_by"]


def test_common_screw_replans_both_parts_and_poses(solids):
    result = plan_slide("test", design(), study(fixings=fixings()), *solids)
    report = result["fixings"]
    rows = report["options"]
    assert len(rows) == 8 and report["selected"] == 7
    assert "arm:fillet_radial_mm" in rows[0]["failures"] and "block_reach" in rows[0]["failures"]
    assert rows[6]["failures"] == ["block_bottom"] and rows[6]["block_reserve_mm"] == pytest.approx(.23)
    assert rows[7]["block_reserve_mm"] == pytest.approx(.43)
    assert rows[7]["arm"]["overlap_min_mm"] == pytest.approx(3.68)
    assert not report["block_thread_verified"] and not report["purchase_authorized"]
    assert not result["production_release"] and not result["actuation_authorized"]
    arm, plate = (resolve_part(PartSpec(**j["part"])) for j in result["trial_jobs"])
    assert arm.holes[0].drill == plate.holes[0].drill == 3.4
    assert arm.holes[0].depth == 8.5 and plate.holes[0].cbore == (6, 4.95)
    screws = result["assemblies"][0]["components"][-6:]
    assert all(c["source"] == "part:Fix" for c in screws)
    assert [c["place"]["offset"] for c in screws] == [
        [-4.3, 34.1, 49], [4.3, 34.1, 49], [10, 31.15, 31], [10, 31.15, 16], [-10, 31.15, 31], [-10, 31.15, 16]]
    assert [c["place"]["rotate"] for c in screws] == [[180, 0, 0]]*2 + [[-90, 0, 0]]*4
    assert report["part"]["parameters"]["Length"] == 10


def test_no_arbitrary_or_unsupported_fastening(solids):
    for changes in [dict(clearances_mm=[3.2]), dict(minimum_bearing_mm=1.),
                    dict(block_min_projection_mm=5.4), dict(block_depth_error_mm=.45)]:
        r = plan_slide("test", design(), study(fixings=fixings(**changes)), *solids)
        assert r["reason"] == "fixing_conflict" and not r["assemblies"] and not r["trial_jobs"]
    options = fixings()["options"]
    del options[1]["root_mm"]
    r = plan_slide("test", design(), study(fixings=fixings(options=options)), *solids)
    assert r["reason"] == "fixing_conflict" and "unknown_root" in r["fixings"]["options"][-1]["failures"]
    r = plan_slide("test", design(), study(fixings=fixings(clearances_mm=[3.5, 3.6])), *solids)
    assert r["reason"] == "ambiguous_geometry" and not r["trial_jobs"]
    with pytest.raises(ValueError, match="duplicate slide"):
        plan_slide("test", design(), study(fixings=fixings(prefix="BOLT")), *solids)
    for changes in [dict(major_mm=4.), dict(clearances_mm=[3.]), dict(pitch_mm=.35), dict(socket_depth_mm=5.),
                    dict(block_seat_depths_mm=[5.4]), dict(trial_code="unknown")]:
        with pytest.raises(ValidationError):
            study(fixings=fixings(**changes))


def test_straight_removal_distinguishes_driver_from_screw_and_checks_both_lifts(solids):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from cadmcp.learn.slide_service import _lift_windows, _straight

    r = plan_slide("test", design(), study(fixings=fixings()), *solids)
    arm = resolve_part(PartSpec(**r["trial_jobs"][0]["part"]))
    assembly, = r["assemblies"]
    screw = r["fixings"]["part"]["parameters"]
    seat = resolve_part(PartSpec(name="Seat", title="Seat", part_no="S", material="AL6061",
                                 base=dict(type="extrude", profile=dict(shape="rect", width=84, height=44),
                                           thickness=7.5),
                                 features=[dict(feature="boss", name="Pad", face="top", height=4,
                                                profile=dict(shape="circle", diameter=6, center=[10, 3]))]))
    product = BRepPrimAPI_MakeBox(gp_Pnt(-20, -10, 11.5), 40, 20, 6).Shape()
    low, high = _straight(assembly, seat, arm, screw, [("test", product)], 19., 54.)
    assert low["arm_extraction_margin_mm"] == 10.5 and high["arm_extraction_margin_mm"] == -8.5
    for state in (low, high):
        assert [item["id"] for item in state["plate"] if item["arm_tip_hits"]] == ["PlateBolt1", "PlateBolt3"]
    assert low["plate"][0]["pad_hits"] and not high["plate"][0]["pad_hits"]
    assert low["plate"][0]["product_hits"] and high["plate"][1]["product_hits"]
    assert not high["plate"][0]["product_hits"]
    # A slimmer probe at the screw axis can pass the arm while the head cannot.
    probes = _straight(assembly, seat, arm, dict(screw, HeadD=3.), [], 19., 54.)
    assert not any(b["arm_tip_hits"] for s in probes for b in s["plate"])
    travel = dict(fixed_gap_mm=1.2, lift_error_mm=.35)
    windows = _lift_windows(assembly, 11.5, screw, .18, 19., 54., travel)
    assert windows["arm_screw_lift_mm"] == pytest.approx([0, 8.77])
    assert windows["plate_screw_lift_without_arm_mm"] == pytest.approx([18.8, 19])
    assert windows["shared_lift_mm"] is None and not windows["motion_verified"]
    assert _lift_windows(assembly, 11.5, screw, .18, 19., 65., travel)["shared_lift_mm"] == [18.8, 19.]
    assert _lift_windows(assembly, 11.5, screw, .18, 19., 41., travel)["arm_screw_lift_mm"] is None
    drive = dict(lower_mm=14.5, upper_mm=17, projection_mm=6.75,
                 trials=[dict(stroke_mm=16, rejected_by=[]), dict(stroke_mm=18.85, rejected_by=["drive_overhead"])])
    conflict = _lift_windows(assembly, 11.5, screw, .18, 19., 54., travel, drive)["drive_and_service"]
    assert conflict["stroke_interval_mm"] is None and conflict["listed_strokes_mm"] == []
    assert conflict["plate_service_sufficient_lift_mm"] == pytest.approx(18.8) and not conflict["direct_path_verified"]
    assert conflict["height_shortfall_mm"] == pytest.approx(1.8) and conflict["max_projection_mm"] == pytest.approx(4.95)
    drive.update(upper_mm=18.9, projection_mm=4.5)
    drive["trials"][1]["rejected_by"] = []
    tight = _lift_windows(assembly, 11.5, screw, .18, 19., 54., travel, drive)["drive_and_service"]
    assert tight["stroke_interval_mm"] == pytest.approx([18.8, 18.9]) and tight["listed_strokes_mm"] == [18.85]


def test_seat_projection_uses_all_four_heads_and_relative_error():
    from cadmcp.learn.slide_service import seat_window

    def project(center, error, lift=18.75):
        assembly = dict(components=[dict(id=f"PlateBolt{i}", place=dict(offset=[x, 30., z+lift]))
                                    for i, (x, z) in enumerate([(12, 9.5), (12, -5.5),
                                                                (-12, 9.5), (-12, -5.5)], 1)])
        return seat_window(assembly, lift, dict(fixed_gap_mm=.75, lift_error_mm=.25), dict(HeadD=5.5),
                           7., [("Pad", center, 4.6, 10.)], error)

    assert project(0, 0)["minimum_lift_mm"] == pytest.approx(16.25)
    assert project(10.5, .1)["minimum_lift_mm"] == pytest.approx(19.25)
    assert project(10.5, .1, 19.25)["selected_lift_sufficient"]
    shifted = project(-7.5, .1)
    # 10 + sqrt(3.5**2 - 2.1**2) + 5.75
    assert shifted["minimum_lift_mm"] == pytest.approx(18.55)
    assert shifted["selected_lift_sufficient"] and not shifted["direct_path_verified"]
    assert [r["limiting_feature"] for r in shifted["holes"]] == ["base", "base", "Pad", "Pad"]
    assert not project(7.5, .6)["selected_lift_sufficient"]
    assert not project(7.5, .1, 18.)["selected_lift_sufficient"]


def test_refit_requires_bounded_error_and_hardware():
    refit = dict(model="Seat", basis="test", pitch_mm=.7, x_pitch_mm=1.3, pad_diameter_mm=5.8,
                 relative_x_error_mm=.07)
    assert study(refit=refit, fixings=fixings(), drive_projection_mm=3.5).refit.model == "Seat"
    for missing in (dict(fixings=fixings()), dict(drive_projection_mm=3.5)):
        with pytest.raises(ValidationError, match="requires fixings"):
            study(refit=refit, **missing)
    for error in (-.01, float("nan"), True):
        with pytest.raises(ValidationError):
            study(refit=dict(refit, relative_x_error_mm=error), fixings=fixings(), drive_projection_mm=3.5)


def test_refit_preserves_baseline_and_fails_closed_on_changed_hardware(monkeypatch):
    from copy import deepcopy
    from cadmcp import station_support
    from cadmcp.learn import slide_refit
    from cadmcp.learn.rest_clamp import ClampTrial
    from cadmcp.station_support import SupportBatch

    clamp = ClampTrial(basis="trial", model="Head", part_no="H", title="Head", material="AL6061",
                       tip_diameter_mm=6.4, web_thickness_mm=7, stock_edge_mm=3.5, top_gap_mm=1.3,
                       minimum_depth_mm=.8, max_recess_mm=1.4, position_error_mm=.08, shift_mm=.18, yaw_deg=.8,
                       half_spans_mm=[10, 11], offsets_y_mm=[0, -2.5], max_tip_share=.56, minimum_reaction_n=.4,
                       pad_mean_limit_mpa=.34, tip_mean_limit_mpa=.37, force_bands_n=[(4, 6)],
                       cases=[dict(name="test", downward_n=0, mx_nmm=0, my_nmm=0)])
    batch = SupportBatch(export_sha256="0"*64, envelope_tolerance_mm=.1, clamp=clamp, tasks=[
        dict(model="Seat", part_no="S", material="AL6061", title="test", stock_edge_mm=2,
             anchor="1", alternatives=["cover"], basis="trial", contact_side="+Z",
             base_thickness_mm=9.5, pad_height_mm=4,
             grid=dict(origin_xy_mm=[0, 0], pad_diameter_mm=6, edge_allowance_mm=.3,
                       minimum_depth_mm=.5, minimum_margin_mm=2, pitch_mm=1))])
    config = study(fixings=fixings(), drive_projection_mm=3.5, refit=dict(
        model="Seat", basis="test", pitch_mm=.6, x_pitch_mm=1.15, pad_diameter_mm=5.6, relative_x_error_mm=.08))
    assembly = dict(components=[dict(source="part:Seat", id="Seat", place=dict(offset=[0, 0, 0]))] + [
        dict(id=f"PlateBolt{i}", place=dict(offset=[x, 31.15, 17.15])) for i, x in enumerate([10, 10, -10, -10], 1)])

    def removal(ok):
        return dict(assemblies=[dict(vertical_clearance=dict(seat_projection=dict(selected_lift_sufficient=ok)))])

    original = design()
    original["clamp"]["statics"] = dict(bands=[dict(force_n=[4, 6], contained=True)])
    original["slide"] = dict(assemblies=[assembly], removal=removal(False), trial_jobs=[],
                             drive_clearance=dict(selected_stroke_mm=19.5),
                             fixings=dict(part=dict(parameters=dict(HeadD=5.5))))
    before = deepcopy(original)

    def plan(*args, layout_filters):
        trial = args[-1]
        assert trial.clamp.half_spans_mm == [11] and trial.clamp.offsets_y_mm == [-2.5]
        check = layout_filters["Seat"]
        assert not check([[-9, -3], [9, -3], [0, 4]])
        assert not check([[-2, -2.2], [2, -2.2], [0, 3]])
        assert check([[-4.6, -4], [4.6, -4], [0, 4.4]])
        return dict(deepcopy(original), results=[dict(task=dict(model="Seat"), reason="test")])

    monkeypatch.setattr(station_support, "plan_supports", plan)
    monkeypatch.setattr(slide_refit, "assess_removal", lambda *a, **kw: removal(True))
    new = deepcopy(original["slide"])
    monkeypatch.setattr(slide_refit, "plan_slide", lambda *a: new)
    args = ("test", {}, [], {}, batch, config, [], original)
    result = slide_refit.refit_seat(*args)
    assert "candidate" in result and not result["production_release"]
    assert result["screening"] == dict(tested=3, seat_clearance=1, force_band=1)
    assert original == before and batch.tasks[0].grid.pad_diameter_mm == 6
    new["fixings"]["part"]["parameters"]["HeadD"] = 6.
    assert "candidate" not in slide_refit.refit_seat(*args)


def test_driver_clear_but_head_hits_and_side_exit_depends_on_pull(solids):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from cadmcp.learn.service_routes import screen_following_driver

    shapes = {"pin": BRepPrimAPI_MakeBox(gp_Pnt(-2, -14, 2.), 4, 2, 2).Shape(),
              "plate": BRepPrimAPI_MakeBox(gp_Pnt(4, -1, -4), 10, 5, 8).Shape()}
    params = dict(head_radius=2.75, overall_length=8., driver_radius=1.6, driver_length=32.,
                  straight_stroke=36., pulls=[8., 11., 17.])
    a = screen_following_driver(shapes, (0, 0, 0), (0, -1, 0), (16, 0, 0), **params)
    assert a["direct"]["contacts"] == ["pin"] and not a["direct_driver"]["contacts"]
    assert a["options"][0]["shift"]["contacts"] == ["plate"]
    assert a["options"][1]["minimum_mm"] == pytest.approx(.4)
    assert a["options"][2]["head"]["contacts"] == ["pin"]
    assert not a["service_authorized"] and not a["retention_verified"]
    for axis in [(0, 0, 0), (1, 1, 0), (0, 0, float("inf"))]:
        with pytest.raises(ValueError):
            screen_following_driver(shapes, (0, 0, 0), (0, -1, 0), axis, **params)
