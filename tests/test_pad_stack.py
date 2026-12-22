from copy import deepcopy

import pytest

from cadmcp.learn import pad_stack as ps
from cadmcp.learn.step_scene import Occurrence


def occurrence(name):
    return dict(id=name, file=name+".step", sha256="1"*64,
                pose=[[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0]])


def stack(**updates):
    data = dict(basis="test", carrier_file="carrier.step", carriers=[occurrence("carrier")],
                pin_diameter_mm=6, tap_pilot_mm=5, pin_trials=[dict(name="pin", length_mm=[22, 22])],
                inset_mm=1, stop_error_mm=0, through_overlap_min_mm=12, blind_overlap_min_mm=6,
                bottom_clearance_mm=.5, screws=[dict(code=str(n), length_mm=n, length_error_mm=0,
                    full_start_mm=0, tip_loss_mm=0) for n in [20, 22, 24, 25]],
                grip_error_mm=0, table_error_mm=0, rear_clearance_mm=.5, tap_entry_loss_mm=0,
                tap_end_loss_mm=0, minimum_thread_mm=8)
    return ps.PadStack.model_validate({**data, **updates})


@pytest.mark.parametrize("n,margin,overlap", [(0, 4.4, 10.6), (1, 2.4, 12.6), (2, .4, 14.6), (3, -.6, 15)])
def test_axial_projection(n, margin, overlap):
    req = stack()
    trial = ps._screw(req, 9.4, 15., req.screws[n])
    assert trial["rear_inset_min_mm"] == margin
    assert trial["thread_min_mm"] == overlap
    assert trial["reasons"] == ([] if n < 2 else ["rear_clearance"])


def test_nonzero_errors_and_incomplete_threads():
    req = stack(table_error_mm=.2, grip_error_mm=.1, tap_entry_loss_mm=.3, tap_end_loss_mm=.5,
                minimum_thread_mm=10)
    screw = req.screws[0].model_copy(update=dict(length_error_mm=.2, tip_loss_mm=.25))
    trial = ps._screw(req, 9.4, 15., screw)
    assert trial["thread_min_mm"] == 9.75
    assert trial["rear_inset_min_mm"] == 3.9
    assert trial["reasons"] == ["thread_overlap"]


@pytest.mark.parametrize("change", [dict(pin_diameter_mm=5), dict(table_error_mm=-1),
    dict(carriers=[occurrence("a"), occurrence("b")]), dict(carriers=[occurrence("c")]*2)])
def test_ambiguous_inputs(change):
    with pytest.raises(ValueError):
        stack(**change)


def test_flat_probe_stops_at_first_material_and_rejects_wrong_position():
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    block = BRepPrimAPI_MakeBox(24, 24, 18).Shape()
    axis = gp_Ax2(gp_Pnt(12, 12, -1), gp_Dir(0, 0, 1))
    bore = BRepPrimAPI_MakeCylinder(axis, 3, 11).Shape()
    body = BRepAlgoAPI_Cut(block, bore).Shape()
    assert ps._probe(body, [12, 12, 0], 6, 18) == pytest.approx(10)
    with pytest.raises(ValueError, match="blocked"):
        ps._probe(body, [12.1, 12, 0], 6, 18)


def test_outlet_registration_requires_complete_unique_vertical_pair():
    pose = occurrence("table")["pose"]
    pair = [dict(rim_center_mm=[3, 5, z], pilot_diameter_mm=5) for z in (0, 15)]
    outlet = dict(center_mm=[3, 5, 0], diameter_mm=5)
    assert ps._top(pose, [pair[::-1]], outlet)[1] == 15
    for bores in ([], [pair, pair], [pair[:1]], [[pair[0], dict(pair[1], rim_center_mm=[3, 6, 15])]]):
        with pytest.raises(ValueError):
            ps._top(pose, bores, outlet)


@pytest.mark.parametrize("fault", ["none", "missing", "shifted", "duplicate", "loss", "wrong_hash"])
def test_stack_registration(monkeypatch, fault):
    report = dict(pads=[dict(residual_mm2=1 if fault == "loss" else 0, covered_table_bores=[
        dict(center_mm=[x, 0, 0], diameter_mm=d) for x, d in [(0, 6), (10, 5)]])])
    bores = [[dict(rim_center_mm=[x, 0, z], pilot_diameter_mm=d) for z in (0, 15)]
             for x, d in [(0, 6), (10, 5)]]
    table = Occurrence.model_validate(occurrence("table"))
    req = stack()
    if fault == "missing":
        report["pads"].append(deepcopy(report["pads"][0]))
    monkeypatch.setattr(ps, "measure_step_shoulders", lambda data: dict(
        sha256="2"*64 if fault == "wrong_hash" else table.sha256, plane_to_plane_bores=bores, candidates=[]))
    monkeypatch.setattr(ps, "_read", lambda _: None)
    monkeypatch.setattr(ps, "_register", lambda *args: dict(solid=None, low=(0, 0, 15), high=(0, 0, 33),
        mounts=[([10.2 if fault == "shifted" else 10, 0, 15], 9.4, 6.6, [10, 0, 24.4], 11, [10, 0, 33])]*(2 if fault == "duplicate" else 1)))
    monkeypatch.setattr(ps, "_probe", lambda *args: 9.2)
    if fault != "none":
        with pytest.raises(ValueError):
            ps.review_stack(report, table, b"", req, b"")
        return
    result = ps.review_stack(report, table, b"", req, b"")["stack"]
    assert result["screened_codes"] == ["20", "22"]
    assert result["pins"]["candidates"][0]["common_inset_mm"] == [.5, 1.7]
    assert "carrier_file" not in result["assumptions"]


def test_driver_scene_requires_access_and_distinct_ids():
    from cadmcp.learn.pad_stack import _driver_scene

    with pytest.raises(ValueError, match="require driver access"):
        stack(driver_obstacles=[occurrence("jaw")])
    with pytest.raises(ValueError, match="identifier"):
        stack(carriers=[occurrence(" ")])
    jaw = Occurrence.model_validate(occurrence("jaw"))
    with pytest.raises(ValueError, match="identifier"):
        _driver_scene({}, [jaw], "Jaw", {})
    for data in ({}, {(jaw.file, jaw.sha256): b"wrong"}):
        with pytest.raises(ValueError, match="digest"):
            _driver_scene({}, [jaw], "table", data)


def test_two_poses_one_driver_obstacle_source(monkeypatch):
    import hashlib

    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from cadmcp.learn.driver_access import _sweep

    data = b"fixture"
    args = occurrence("jaw")
    args["sha256"] = hashlib.sha256(data).hexdigest()
    one = Occurrence.model_validate(args)
    args["id"] = "jaw2"
    args["pose"][0][3] = 20
    two = Occurrence.model_validate(args)
    calls = []

    def read(source):
        calls.append(source)
        return BRepPrimAPI_MakeBox(10, 10, 10).Shape()

    monkeypatch.setattr(ps, "_read", read)
    scene = ps._driver_scene({}, [one, two], "table", {(one.file, one.sha256): data})
    assert calls == [data]
    for x, key in [(5, "jaw"), (25, "jaw2")]:
        hit, = _sweep(scene, [x, 5, -10], 1)["obstacles"]
        assert hit["obstacle"] == key and hit["status"] == "blocked"
        assert hit["first_overlap_mm"] == pytest.approx(10)
    assert _sweep(scene, [15, 5, -10], 1)["obstacles"] == []
