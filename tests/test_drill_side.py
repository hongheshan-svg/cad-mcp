from itertools import product

import pytest

from cadmcp.drill_route import DrillRoute
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from test_drill_fixture import layout, loaded, screen
from test_drill_route import bound


def restrained(**options):
    row = layout()
    edges = dict(stops_x_mm=[-16.75, 13.25], end_y_mm=4.25, push_x_y_mm=-.75, push_y_x_mm=-3,
                 push_x_n=[9, 12], push_y_n=[21, 25], size_mm=3.5, error_mm=.12, depth_mm=7,
                 area_min_mm2=7.5, capacity_n=40, mean_limit_mpa=5) | options
    row["contacts"]["edges"] = edges
    for name, x, y in [("StopA", -16.75, -18.75), ("StopB", 13.25, -18.75), ("StopX", -24.75, 4.25),
                       ("PushX", 24.75, -.75), ("PushY", -3, 18.75)]:
        row["bounds"][name] = bound(x-2.5, y-2.5, x+2.5, y+2.5, -3)
    return row


def compare(rows=None, torque=30):
    return loaded(rows or dict(a=restrained()), side=dict(force_abs_n=[2, 3], torque_abs_nmm=torque, max_depth_mm=11))


def test_side_forces_against_independent_corner_balance():
    req = compare()
    result = screen(req)["setups"]["a"]["fixture"]
    side = result["edges"]
    assert side["status"] == "side_screen_passed"
    extrema = dict(StopX=[], StopA=[], StopB=[])
    for da, db, ds, dix, diy in product([-.12, .12], repeat=5):
        a, b, y, ix, iy = -16.75+da, 13.25+db, 4.25+ds, -.75+dix, -3+diy
        for x, fx, fy, mz, px, py in product([-9.5, 9.5], [-2, 2], [-3, 3], [-30, 30], [9, 12], [21, 25]):
            rx = px-fx
            ry = py-fy
            moment = y*rx-ix*px+iy*py-x*fy-mz
            ra = (b*ry-moment)/(b-a)
            for key, value in zip(extrema, (rx, ra, ry-ra)):
                extrema[key].append(value)
    for key, values in extrema.items():
        actual = side["reactions"][key]
        assert actual["minimum_n"] == pytest.approx(min(values))
        assert actual["maximum_n"] == pytest.approx(max(values))
    assert result["combined_moment_abs_nmm"] == pytest.approx([27.36, 17.12])
    assert result["lower"]["command_n"] > screen(loaded())["setups"]["normal"]["fixture"]["lower"]["command_n"]
    assert req.loads.moment_abs_nmm == (0, 0)
    req.radial_error_mm = .2
    wider = screen(req)["setups"]["a"]["fixture"]["edges"]["reactions"]
    assert wider["StopA"]["minimum_n"] < min(extrema["StopA"])


def test_both_signs_of_torque_at_predicted_stop_limit():
    req = compare()
    req.radial_error_mm = .15
    side = screen(req)["setups"]["a"]["fixture"]["edges"]
    margin = side["stop_torque_margin"]
    assert margin["additional_abs_nmm"] > 0
    limit = req.loads.side.torque_abs_nmm+margin["additional_abs_nmm"]
    req.loads.side.torque_abs_nmm = limit-.001
    assert screen(req)["comparison"]["preferred"] == ["a"]
    req.loads.side.torque_abs_nmm = limit+.001
    failed = screen(req)["setups"]["a"]["fixture"]["edges"]
    assert margin["stop"] in failed["failures"]
    assert failed["stop_torque_margin"]["additional_abs_nmm"] == pytest.approx(-.001)


def test_side_risk_blocks_selection_and_drawing():
    cheap = restrained(push_x_n=[1, 2])
    cheap["residual_risk"] = 0
    req = compare(dict(loose=cheap, overload=restrained(mean_limit_mpa=2), good=restrained()))
    report = screen(req)
    assert report["comparison"]["preferred"] == ["good"]
    for key, contact, cause in [("loose", "StopX", "insufficient_contact"), ("overload", "PushY", "capacity_exceeded")]:
        failure = report["setups"][key]
        assert failure["fixture"]["edges"]["failures"][contact] == [cause]
        assert "visits" not in failure
    req.loads.side.torque_abs_nmm = 900
    assert not screen(req)["comparison"]["preferred"]


def test_each_fixture_requires_side_data_and_cover():
    with pytest.raises(ValueError, match="side loads"):
        compare(dict(a=layout()))
    with pytest.raises(ValueError, match="side loads"):
        loaded(dict(a=restrained()))
    with pytest.raises(ValueError, match="effective area"):
        compare(dict(a=restrained(area_min_mm2=13)))
    req = compare()
    req.setups["a"].bounds.pop("PushX")
    with pytest.raises(ValueError, match="cover side"):
        screen(req)
    for row in [restrained(depth_mm=13.5), restrained(stops_x_mm=[13.25, -16.75])]:
        assert screen(compare(dict(a=row)))["setups"]["a"]["fixture"]["status"] == "edge_contact_conflict"
    row = restrained()
    row["bounds"]["extra"] = bound(-17.75, -19.75, -15.75, -18.75, 0)
    assert not screen(compare(dict(a=row)))["comparison"]["preferred"]


def test_side_gauges_use_one_part_and_touch_correct_faces():
    trial = dict(workpiece=dict(file="TestBlock.SLDPRT", sha256="c"*64), part_no="G1", revision="T2",
                 pad_height_mm=5.5, tip_height_mm=3.5)
    req = DrillRoute(**(compare().model_dump() | dict(fixture_drawing=trial)))
    result = screen(req)["fixture_trial"]
    assert not result["production_release"]
    parts = [PartSpec(**p) for p in result["parts"]]
    assert len(parts) == 3 and parts[-1].name == "FixtureEdge"
    asm = AssemblySpec(**result["assembly"])
    assert len(asm.components) == 11
    actual = {c.id: list(c.place.offset) for c in asm.components if c.source == "part:FixtureEdge"}
    assert actual == dict(StopA=[-16.75, -18.75, 4.75], StopB=[13.25, -18.75, 4.75], StopX=[-24.75, 4.25, 4.75],
                          PushX=[24.75, -.75, 4.75], PushY=[-3, 18.75, 4.75])
    assert DrawingSpec(**result["drawing"]).title_block["designer"] == "AI"
    sheets = [DrawingSpec(**row) for row in result["gauge_drawings"]]
    assert {s.model: s.title_block["Quantity"] for s in sheets} == {
        "FixturePad1": "3", "FixtureTip1": "2", "FixtureEdge": "5"}
    assert len({s.name for s in sheets}) == len(sheets) == 3
    for sheet in sheets:
        assert sheet.title_block["designer"] == "AI" and sheet.title_block["revision"] == "T2"
        assert any("禁止采购" in note for note in sheet.notes)
