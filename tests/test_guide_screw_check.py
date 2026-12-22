import math

import pytest

from cadmcp.guide_screw_check import GuideScrewCheck, check_guide_screws


def trial():
    screw = dict(basis="example", model="Screw", part_no="T3", material="SUS304", thread="M4",
                 pitch_mm=.7, length_mm=30, socket_flats_mm=3, socket_depth_mm=2)
    strip = dict(basis="test", model="Strip", part_no="T2", title="strip", material="AL6061",
                 strip_width_mm=12, strip_length_mm=52, strip_thickness_mm=8, rear_space_mm=11,
                 thread="M4", full_thread_lengths_mm=[30], head_diameters_mm=[6.78, 7.22],
                 head_height_max_mm=4, passage_mm=4.5, passage_error_mm=.08, radial_error_mm=.12,
                 stack_error_mm=.2, thread_loss_mm=.7, minimum_engagement_mm=4, minimum_wall_mm=1.5,
                 minimum_bearing_mm=.8, screw=screw)
    parts = {k: dict(sha256=str(i)*64, configuration="default")
             for i, k in enumerate(("plate", "sleeve", "strip", "screw"))}
    mount = dict(assembly="Seat", x_mm=34, y_mm=19, tail_z_mm=.35, shoulder_z_mm=24.6, retainer=strip)
    obs = dict(name="Seat", parts={}, transforms_mm={}, method="exact", count=4, hits=[], unconfirmed_count=0)

    def place(role, x, y, z, s=1):
        name = f"{role}_{x}_{y}"
        obs["parts"][name] = parts[role].copy()
        obs["transforms_mm"][name] = [[1, 0, 0, x], [0, s, 0, y], [0, 0, s, z], [0, 0, 0, 1]]
        return name

    place("plate", 0, 0, 0)
    for x in (-34, 34):
        bar = place("strip", x, 0, -8)
        for y in (-19, 19):
            place("sleeve", x, y, .35)
            bolt = place("screw", x, y, 28.6, -1)
            obs["hits"].append(dict(components=[bolt, bar], centroid_mm=[x, y, -2.7],
                                    volume_mm3=math.pi*(2**2-1.65**2)*5.4))
    return dict(basis="test", mount=mount, parts=parts, observation=obs)


def test_match_uses_pose_and_each_exact_region():
    args = trial()
    result = check_guide_screws(GuideScrewCheck(**args))
    assert result["pilot_pattern_indices"] == [0, 1, 2, 3]
    assert not result["production_release"] and not result["thread_verified"]
    obs = args["observation"]
    obs["hits"][0]["centroid_mm"] = None
    obs["hits"][1]["volume_mm3"] *= 2
    obs["hits"].append(obs["hits"][2])
    obs.update(count=5, unconfirmed_count=1)
    result = check_guide_screws(GuideScrewCheck(**args))
    assert result["other_hit_indices"] == [0, 1, 2, 4]
    assert result["unconfirmed_count"] == 1
    assert result["pilot_pattern_indices"] == [3]


@pytest.mark.parametrize("change", ["pose", "part", "count", "identity", "thread", "socket"])
def test_rejects_inconsistent_observations(change):
    args = trial()
    obs = args["observation"]
    if change == "pose":
        obs["transforms_mm"]["screw_34_19"][2][3] += .01
    if change == "part":
        obs["parts"]["sleeve_34_19"]["configuration"] = "other"
    if change == "count":
        obs["hits"].pop()
    if change == "identity":
        args["parts"]["strip"] = args["parts"]["screw"]
    if change == "thread":
        args["mount"]["retainer"]["screw"]["pitch_mm"] = .5
    if change == "socket":
        args["mount"]["retainer"]["screw"]["socket_depth_mm"] = 4.5
    with pytest.raises(ValueError):
        check_guide_screws(GuideScrewCheck(**args))


def access_inputs():
    return dict(basis="trial", socket_flats_min_mm=3, straight_start_mm=.1, straight_end_mm=1.9,
                  insertion_mm=1.6, depth_error_mm=.1, engagement_min_mm=1.2, bottom_gap_mm=.15,
                  centering_mm=.008, phase_error_deg=.3, passage_gap_mm=.4, withdrawal_mm=3.5,
                  clear_radius_mm=9, clear_height_mm=75, follow_mm=36,
                  drivers=[dict(code="Hex", cost=1, flats_max_mm=2.96, straight_mm=14,
                                tail=[dict(length_mm=18, diameter_max_mm=11)])])


def test_withdrawal_requires_follow_then_tool_separation():
    params = access_inputs()
    for changes, failures in [({}, []), (dict(clear_height_mm=69), ["ceiling"]),
                              (dict(follow_mm=34), ["screw_not_clear"]),
                              (dict(clear_radius_mm=5.4), ["radial_space"])]:
        req = GuideScrewCheck(**trial(), access={**params, **changes})
        outcome = check_guide_screws(req)["access"]
        assert outcome["drivers"][0]["rejected_by"] == failures
        assert not outcome["service_authorized"]


def staged_trial(**changes):
    transfer = dict(unscrew_mm=6.5, side_span_mm=[7.4, 41.6], side_radius_mm=6.5,
                    park_offset_mm=13, pickup_radius_mm=5.5, pickup_height_mm=7)
    params = dict(access_inputs(), clear_height_mm=46.35, staged={**transfer, **changes})
    return check_guide_screws(GuideScrewCheck(**trial(), access=params))["access"]


def test_transfer_keeps_the_pickup_and_parked_driver_in_the_envelope():
    report = staged_trial()
    row, = report["drivers"]
    assert report["candidates"] == ["Hex"] and not report["service_authorized"]
    assert row["transfer"]["driver_span_mm"] == [8.3, 40.5]
    assert row["transfer"]["remaining_lift_mm"] == 29.5
    assert not row["transfer"]["handoff_verified"]
    assert row["height_required_mm"] == 43 and row["height_margin_mm"] == 3.35
    assert staged_trial(side_radius_mm=5.908, park_offset_mm=11.408)["candidates"]
    with pytest.raises(ValueError, match="corridor"):
        staged_trial(side_span_mm=[30, 30])


@pytest.mark.parametrize("changes, reason", [
    (dict(unscrew_mm=5.9), "thread_not_clear"), (dict(unscrew_mm=36), "no_pickup_travel"),
    (dict(side_span_mm=[8, 41.6]), "side_floor"), (dict(side_span_mm=[6, 40.5]), "side_roof"),
    (dict(side_radius_mm=5.907), "side_radius"), (dict(park_offset_mm=11.407), "parked_driver"),
    (dict(pickup_radius_mm=9), "radial_space"), (dict(pickup_height_mm=10.35), "ceiling"),
])
def test_transfer_rejects_incomplete_or_colliding_sweeps(changes, reason):
    report = staged_trial(**changes)
    assert reason in report["drivers"][0]["rejected_by"] and not report["candidates"]


def test_lifted_head_requires_recorded_pose_and_identity():
    args = trial()
    args["mount"]["raised_head_mm"] = [0, 1.5, 68]
    with pytest.raises(ValueError, match="together"):
        GuideScrewCheck(**args)
    identity = dict(configuration="default", sha256="f"*64)
    args["parts"]["head"] = identity
    capture = args["observation"]
    capture["parts"]["extra"] = identity
    capture["transforms_mm"]["extra"] = [[1, 0, 0, 0], [0, -1, 0, 1.5], [0, 0, -1, 68], [0, 0, 0, 1]]
    assert check_guide_screws(GuideScrewCheck(**args))["head"] == "extra"
    capture["transforms_mm"]["extra"][2][-1] -= .1
    with pytest.raises(ValueError, match="unresolved"):
        check_guide_screws(GuideScrewCheck(**args))


def test_direction_choices_keep_clearance_before_reducing_setups():
    from cadmcp.learn.service_routes import choose_routes

    sites = [dict(screw=screw, options=[dict(azimuth_deg=a, corridor=dict(minimum_mm=d), rejected_by=[])
                                        for a, d in enumerate(values)])
             for screw, values in (("A", [2, 5, 5]), ("B", [4, 3, 4]))]
    assert choose_routes(sites, [0, 1, 2]) == ({"A": 2, "B": 2}, dict(azimuth_deg=2, minimum_mm=4))
    sites[1]["options"][2]["rejected_by"] = ["collision"]
    assert choose_routes(sites, [0, 1, 2]) == ({"A": 1, "B": 0}, dict(azimuth_deg=1, minimum_mm=3))
    sites[1]["options"] = []
    assert choose_routes(sites, [0, 1, 2]) == (None, None)


def test_sweep_checks_midpath_and_distinguishes_corridor_contact():
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from cadmcp.learn.service_routes import screen_routes

    stage = dict(unscrew_mm=6.5, side_span_mm=[7.4, 41.6], side_radius_mm=6.5,
                 park_offset_mm=30, pickup_radius_mm=5.5, pickup_height_mm=7)
    req = GuideScrewCheck(**trial(), access=dict(access_inputs(), staged=stage))
    driver, = check_guide_screws(req)["access"]["drivers"]
    blocks = dict(middle=BRepPrimAPI_MakeBox(gp_Pnt(14, -1, 20), 2, 2, 2).Shape(),
                  tangent=BRepPrimAPI_MakeBox(gp_Pnt(-7, 14, 20), .5, 2, 2).Shape())
    result = screen_routes(blocks, [0, 0, 0], [0, 90, 180], req.access, driver)
    hit, tangent, clear = result["options"]
    assert hit["driver"]["contacts"] == ["middle"] and "driver_clearance" in hit["rejected_by"]
    assert tangent["rejected_by"] == ["side_corridor"]
    assert tangent["driver"]["minimum_mm"] == pytest.approx(.992)
    assert not clear["rejected_by"]


def test_route_pruning_preserves_contacts_and_exact_minima(monkeypatch):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from cadmcp.learn import service_routes

    stage = dict(unscrew_mm=6.5, side_span_mm=[7.4, 41.6], side_radius_mm=6.5,
                 park_offset_mm=20, pickup_radius_mm=5.5, pickup_height_mm=7)
    req = GuideScrewCheck(**trial(), access=dict(access_inputs(), staged=stage))
    driver, = check_guide_screws(req)["access"]["drivers"]
    blocks = {str(i): BRepPrimAPI_MakeBox(gp_Pnt(x, y, 20), 1, 1, 1).Shape()
              for i, (x, y) in enumerate([(13, 13), (15, 15), (31, -7), (-70, 0)])}
    args = blocks, [0, 0, 0], [0, 45, 270], req.access, driver
    result = service_routes.screen_routes(*args)
    assert result["options"][1]["driver"]["contacts"] == ["0", "1"]
    monkeypatch.setattr(service_routes, "_box_gap", lambda *_: 0)
    assert service_routes.screen_routes(*args) == result


def test_route_export_must_cover_capture_and_match_both_files(tmp_path):
    from cadmcp.changeset import _sha256
    from cadmcp.errors import CadError
    from cadmcp.gateway.station_input import service_routes
    from cadmcp.guide_screw_check import GuideRoutes
    from cadmcp.policy import Policy

    data = trial()
    stage = dict(unscrew_mm=6.5, side_span_mm=[7.4, 41.6], side_radius_mm=6.5,
                 park_offset_mm=16, pickup_radius_mm=5.5, pickup_height_mm=7)
    exports = []
    for key, part in data["parts"].items():
        native = tmp_path / (key + ".SLDPRT")
        step = tmp_path / (key + ".step")
        native.write_text(key, encoding="utf-8")
        step.write_text(key, encoding="utf-8")
        part["sha256"] = _sha256(native)
        for name, item in data["observation"]["parts"].items():
            if name.startswith(key + "_"):
                item.update(part)
        exports.append(dict(native=str(native), native_sha256=part["sha256"], configuration=part["configuration"],
                            step=str(step), sha256="0"*64))
    policy = Policy(tmp_path, tmp_path/"unreleased")
    req = GuideScrewCheck(**data, access=dict(access_inputs(), staged=stage))
    report = check_guide_screws(req)
    study = GuideRoutes(driver="Hex", azimuths_deg=[0, 90], exports=exports)
    with pytest.raises(ValueError, match="distinct"):
        GuideRoutes(driver="Hex", azimuths_deg=[0, 0], exports=exports)
    with pytest.raises(CadError, match="hash mismatch"):
        service_routes(policy, req, report, study)
    native.write_text("replaced", encoding="utf-8")
    with pytest.raises(CadError, match="part changed"):
        service_routes(policy, req, report, study)
    study.exports[0].configuration = "other"
    with pytest.raises(CadError, match="cover"):
        service_routes(policy, req, report, study)
