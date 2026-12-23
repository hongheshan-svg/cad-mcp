from copy import deepcopy

import pytest

from cadmcp.port_body import PortBody
from cadmcp.learn.port_body import _pair, _paths, reconstruct, review_ports


def spec(left=7):
    def port(name, side, depth, x=None):
        return dict(name=name, side=side, x_mm=x, bands=[dict(length_mm=depth, diameter_mm=2)],
                    point_deg=90)
    return dict(basis="synthetic test", length_mm=20, diameter_mm=10, chamfer_mm=.2,
                flats=[dict(side="-Z", start_mm=-4, end_mm=4, radius_mm=4)],
                ports=[port("L", "-X", left), port("T", "-Z", 5, 0), port("R", "+X", 9.5)],
                pairs=[dict(first="L", second=s, intent="isolate", minimum_web_mm=.5)
                       for s in ["R", "T"]] + [dict(first="R", second="T", intent="connect")])


@pytest.mark.parametrize("failure", ["duplicate", "missing", "threshold", "off_flat", "repeat", "same_axis"])
def test_invalid_spec(failure):
    raw = spec()
    if failure == "duplicate":
        raw["ports"][1]["name"] = "l"
    elif failure == "missing":
        raw["pairs"].pop()
    elif failure == "threshold":
        raw["pairs"][0].pop("minimum_web_mm")
    elif failure == "off_flat":
        raw["ports"][1]["x_mm"] = 3
    elif failure == "repeat":
        raw["pairs"].append(deepcopy(raw["pairs"][1]))
    else:
        raw["ports"][0]["side"] = "+X"
    with pytest.raises(ValueError):
        PortBody.model_validate(raw)


def check(left):
    pytest.importorskip("OCP")
    request = PortBody.model_validate(spec(left))
    body, cuts, ports = reconstruct(request)
    rows = [_pair(pair, cuts[pair.first], cuts[pair.second]) for pair in request.pairs]
    _paths(rows)
    return rows


def test_drill_tip_nominal_boundary_and_uncertain_contact():
    a, b, c = check(7)
    assert a["gap_mm"] == pytest.approx(1.5)
    assert b["gap_mm"] == pytest.approx(1.)
    assert b["status"] == "isolated" and c["status"] == "connected"
    assert check(7.5)[1]["status"] == "web_review"
    assert check(8)[1]["status"] == "unresolved"


def test_indirect_leak_even_with_positive_web():
    a, b, c = check(8.25)
    assert a["gap_mm"] > 0 and a["status"] == "indirect_connection"
    assert a["path"] == ["L", "T", "R"]
    assert b["status"] == "unexpected_connection"


def test_outside_stock_and_reimport(tmp_path):
    pytest.importorskip("OCP")
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    with pytest.raises(ValueError, match="leaves"):
        reconstruct(PortBody.model_validate(spec(21)))
    req = PortBody.model_validate(spec())
    dest = tmp_path/"test.step"
    writer = STEPControl_Writer()
    writer.Transfer(reconstruct(req)[0], STEPControl_AsIs)
    writer.Write(str(dest))
    data = dest.read_bytes()
    report = review_ports(req, data)
    assert not report["issues"] and report["production_release"] is False
    changed = review_ports(PortBody.model_validate(spec(6)), data)
    assert changed["extra_solid"] and "source_geometry_mismatch" in changed["issues"]


def test_midplane_cut_does_not_retry_a_failed_feature():
    from types import SimpleNamespace
    from cadmcp.adapters.solidworks.executor import SwExecutor, OpFailed

    calls = []
    ex = object.__new__(SwExecutor)
    ex.model = SimpleNamespace(FeatureManager=SimpleNamespace(FeatureCut4=lambda *args: calls.append(args)))
    ex._select_sketch = lambda _: None
    ex.c = SimpleNamespace(swEndCondMidPlane=6, swEndCondBlind=0)
    with pytest.raises(OpFailed):
        ex.op_extrude_cut("flat", "sk", "mid_plane", 12)
    args, = calls
    assert args[3] == 6 and args[5] == pytest.approx(.012)


def test_port_body_readback_before_save():
    from types import SimpleNamespace
    from cadmcp.adapters.solidworks.executor import SwExecutor, OpFailed

    ex = object.__new__(SwExecutor)
    props = [.001, 0., -.002, 2e-6]
    bodies = [SimpleNamespace(GetMassProperties=lambda density: props)]
    ex.model = SimpleNamespace(GetBodies2=lambda *args: bodies)
    ex._qi = lambda obj, _: obj
    ex._k = lambda _, default: default
    ex.readback = {}
    assert ex.op_verify_port_body(2000, [1, 0, -2])["center_mm"] == [1, 0, -2]
    for vol, center in [(2001, -2), (2000, 2), (float("nan"), -2)]:
        with pytest.raises(OpFailed):
            ex.op_verify_port_body(vol, [1, 0, center])
    bodies.append(bodies[0])
    with pytest.raises(OpFailed, match="one port body"):
        ex.op_verify_port_body(2000, [1, 0, -2])


def window(**updates):
    from cadmcp.port_depth import PortDepthWindow

    data = dict(port="L", basis="trial", shortest_mm=5, longest_mm=12, step_mm=.05,
                error_mm=.1, point_min_deg=90, point_max_deg=100)
    return PortDepthWindow.model_validate(data | updates)


def test_depth_window_includes_tip_and_rejects_boundary():
    pytest.importorskip("OCP")
    from cadmcp.learn.port_body import plan_ports

    req = PortBody.model_validate(spec(8))
    result, body = plan_ports(req, window())
    assert body is not None and req.ports[0].bands[0].length_mm == 8
    search = result["depth_search"]
    # Side wall starts at x=-1, left entry at -10. Subtract 1 mm tip,
    # .1 mm overtravel and .5 mm web. Equality at 7.4 is a held boundary.
    assert search["window_mm"] == [5, 7.35]
    assert search["next_deeper"]["setting_mm"] == 7.4
    assert search["selected_mm"] == 7.35
    assert result["candidate"]["ports"][0]["bands"][-1]["length_mm"] == 7.35
    assert not result["production_release"]
    result, body = plan_ports(req, window(shortest_mm=7.4))
    assert body is None and result["candidate"] is None
    assert result["issues"] == ["no_terminal_depth"]


def test_depth_search_needs_shallow_connection_and_deep_isolation():
    pytest.importorskip("OCP")
    from cadmcp.learn.port_body import plan_ports

    req = PortBody.model_validate(spec())
    result, _ = plan_ports(req, window(port="R", shortest_mm=7, longest_mm=14,
                                        point_max_deg=90, step_mm=.1))
    # R must reach the side hole at x=1, but must stop before x=-1.5.
    s = result["depth_search"]
    assert s["window_mm"] == [8.2, 10.3]
    assert s["next_shallower"]["setting_mm"] == 8.1
    assert s["next_deeper"]["setting_mm"] == 10.4
    assert s["selected_mm"] == 9.5


def test_grid_tie_break_and_logarithmic_search():
    from cadmcp.port_depth import search_depth

    calls = []
    def check(port, deep):
        n = port.bands[-1].length_mm
        calls.append(n)
        return dict(passed=n < 9 if deep else n > 6)

    req = PortBody.model_validate(spec(7.0005))
    _, r = search_depth(req, window(step_mm=.001, longest_mm=9999), check)
    assert r["selected_mm"] == 7 and r["window_mm"] == [6.101, 8.899]
    assert len(calls) < 60


@pytest.mark.parametrize("changes", [dict(shortest_mm=1, error_mm=1), dict(step_mm=0),
                                     dict(shortest_mm=13), dict(point_max_deg=89)])
def test_invalid_depth_range(changes):
    with pytest.raises(ValueError):
        window(**changes)


def test_perpendicular_junction_does_not_count_drill_tips():
    pytest.importorskip("OCP")
    from cadmcp.learn.port_body import plan_ports

    data = spec()
    data["pairs"][-1]["junction_diameter_mm"] = 1
    request = PortBody.model_validate(data)
    original, _ = plan_ports(request)
    assert original["pairs"][-1]["status"] == "junction_review"
    assert original["pairs"][-1]["common_mm3"] > 0
    assert original["pairs"][-1]["straight_core_diameter_mm"] == 0
    with_depth, _ = plan_ports(request, window(port="R", point_max_deg=90))
    assert with_depth["issues"] == ["no_terminal_depth"]
    data["pairs"][0]["minimum_web_mm"] = .1
    adjusted, _ = plan_ports(PortBody.model_validate(data), window(port="R", point_max_deg=90))
    assert adjusted["depth_search"]["selected_mm"] == 10.65
    assert adjusted["depth_search"]["shallow"]["pairs"][0]["straight_core_diameter_mm"] == pytest.approx(1.1)


def test_ball_limit_at_step_and_parallel_rejection():
    from cadmcp.port_body import junction_limit

    data = spec()
    data["ports"][2]["bands"] = [dict(length_mm=9.6, diameter_mm=.6), dict(length_mm=2, diameter_mm=2)]
    req = PortBody.model_validate(data)
    # Nearest rim is .4 axially and .3 radially away from the crossing.
    assert junction_limit(req, req.pairs[-1]) == pytest.approx(1.)
    data["pairs"][0] = dict(first="L", second="R", intent="connect", junction_diameter_mm=1)
    with pytest.raises(ValueError, match="perpendicular"):
        PortBody.model_validate(data)


def tapped(depth=2, lead=1.9, clearance=.2):
    return dict(basis="trial thread envelope", major_max_mm=2.6, thread_depth_mm=depth,
                process=dict(basis="trial process", lead_mm=lead, overtravel_mm=.1,
                             bottom_clearance_mm=clearance))


def test_thread_ring_tangent_requires_review():
    pytest.importorskip("OCP")
    from cadmcp.learn.port_body import plan_ports

    raw = spec()
    raw["ports"][1]["tap"] = tapped(3, 1)
    report, _ = plan_ports(PortBody.model_validate(raw))
    hit, = report["tap_review"]["taps"]["T"]["interruptions"]
    assert hit["status"] == "contact_or_unresolved"
    assert hit["first_intrusion_mm"] is None and report["candidate"] is None


def test_process_envelope_and_shallow_bottom_bound():
    pytest.importorskip("OCP")
    from cadmcp.learn.port_body import plan_ports

    raw = spec()
    raw["ports"][1]["tap"] = tapped()
    raw["pairs"][1]["minimum_web_mm"] = .8
    checked, _ = plan_ports(PortBody.model_validate(raw))
    assert checked["pairs"][1]["gap_mm"] == pytest.approx(1)
    web, = checked["tap_review"]["isolation"]
    assert web["gap_mm"] == pytest.approx(.7) and web["status"] == "web_review"
    # A shorter L pilot restores the wall, a longer L pilot is rejected.
    changed, _ = plan_ports(PortBody.model_validate(raw), window())
    assert changed["depth_search"]["window_mm"] == [5, 6.75]
    assert changed["candidate"] is not None
    raw = spec()
    raw["ports"][0]["bands"][0]["length_mm"] = 6.45
    raw["ports"][0]["tap"] = tapped(4, 1.9, .4)
    ok, _ = plan_ports(PortBody.model_validate(raw), window())
    assert ok["depth_search"]["window_mm"] == [6.5, 7.35]
    assert ok["depth_search"]["shallow"]["tap_review"]["taps"]["L"]["bottom"]["margin_mm"] == 0
    assert ok["depth_search"]["next_shallower"]["tap_review"]["taps"]["L"]["reasons"] == ["tap_bottom_stock"]


def test_invalid_tap_and_digest_binding():
    raw = spec()
    plain = PortBody.model_validate(raw).spec_digest()
    raw["ports"][0]["tap"] = tapped()
    assert PortBody.model_validate(raw).spec_digest() != plain
    raw["ports"][0]["tap"]["major_max_mm"] = 2
    with pytest.raises(ValueError, match="single pilot"):
        PortBody.model_validate(raw)


def flat_search(**changes):
    from cadmcp.port_flat import PortFlatSearch

    return PortFlatSearch.model_validate(dict(port="T", radii_mm=[4.4, 4, 4.2],
                                             error_mm=.05, seat_diameter_mm=4.8,
                                             basis="trial") | changes)


def test_flat_search_nearest_setting_and_invalid_constraints():
    pytest.importorskip("OCP")
    from cadmcp.learn.port_body import plan_ports

    req = PortBody.model_validate(spec())
    report, _ = plan_ports(req, flat=flat_search(radii_mm=[4.1, 3.9, 5], error_mm=0))
    assert report["flat_search"]["selected_mm"] == 3.9
    assert report["flat_search"]["trials"][-1]["samples"][0]["issues"] == ["flat_outside_stock"]
    with pytest.raises(ValueError, match="one search"):
        plan_ports(req, window(), flat=flat_search())
    with pytest.raises(ValueError, match="radial"):
        plan_ports(req, flat=flat_search(port="L"))
    with pytest.raises(ValueError, match="exceed"):
        plan_ports(req, flat=flat_search(seat_diameter_mm=2))
    with pytest.raises(ValueError, match="repeated"):
        flat_search(radii_mm=[4, 4])
    raw = spec()
    raw["ports"][0].update(side="-Z", x_mm=-2.5)
    with pytest.raises(ValueError, match="shared"):
        plan_ports(PortBody.model_validate(raw), flat=flat_search())


def test_flat_stock_rejects_invalid_grid_and_skips_incompatible_blank():
    pytest.importorskip("OCP")
    from cadmcp.learn.port_body import plan_ports

    with pytest.raises(ValueError, match="repeated stock"):
        flat_search(stock_diameters_mm=[10, 10])
    with pytest.raises(ValueError, match="48"):
        flat_search(stock_diameters_mm=list(range(10, 27)))
    raw = spec()
    raw["flats"].append(dict(side="+Z", start_mm=-4, end_mm=4, radius_mm=4.9))
    grid = flat_search(radii_mm=[4], stock_diameters_mm=[9.6, 10.6], error_mm=0)
    report, _ = plan_ports(PortBody.model_validate(raw), flat=grid)
    assert report["flat_search"]["trials"][0]["samples"][0]["issues"] == ["incompatible_blank"]
    assert report["flat_search"]["selected_diameter_mm"] == 10.6


def installation(**changes):
    return dict(basis="synthetic assembly", travel_x_mm=[0, 10], clearance_mm=0,
                fitting_box_mm=[-1, 1, -1, 1, -7, -3],
                stationary_mm={"guard": [4, 5, -1, 1, -9, -7.25]}) | changes


def test_installation_co_motion_direction_clearance_and_stock():
    from cadmcp.port_installation import PortInstallation, screen_installation

    i = PortInstallation.model_validate(installation(
        fitting_neighbours_mm={"nut": [4, 5, -1, 1, -9, -6]}, clearance_mm=.5))
    check = screen_installation(i, 20, 10, "+Z", 4, 4.3, .05)
    assert check["nearest"]["fitting"]["min_box_gap_mm"] == .5
    assert check["pairs"] == 3 and len(check["review"]) == 1
    assert check["review"][0]["obstacle"] == "guard"
    wider = screen_installation(i, 20, 14, "+Z", 4, 4.4, .05)
    assert wider["review"][0]["part"] == "body"
    assert wider["review"][0]["min_box_gap_mm"] == .25
    assert screen_installation(i, 20, 10, "+Z", 4, 4.4, .05)["passed"]
    i = PortInstallation.model_validate(installation(
        travel_x_mm=[-15, -5], fitting_neighbours_mm={"rod": [-2, -1, -1, 1, -5, -4]}))
    row, = screen_installation(i, 20, 10, "-Z", 4, 4, 0)["review"]
    assert row["co_moving"] and row["closest_travel_mm"] == [-15, -5]


@pytest.mark.parametrize("changes", [
    dict(travel_x_mm=[1, -1]), dict(fitting_box_mm=[0]*6),
    dict(fitting_neighbours_mm={"guard": [1, 2, 3, 4, 5, 6]}), dict(clearance_mm=-1)])
def test_installation_rejects_invalid_frames(changes):
    with pytest.raises(ValueError):
        flat_search(installation=installation(**changes))
