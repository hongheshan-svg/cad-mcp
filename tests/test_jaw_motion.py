"""Check relative stage travel, stop control and remaining stroke in pickup coordinates."""
import pytest
from pydantic import ValidationError

from cadmcp.ir.assembly_resolve import translate
from cadmcp.jaw_motion import RouteMechanism, review_axes
from cadmcp.jaw_route import JawRoute, review_route
from test_jaw_pickup import box
from test_jaw_route import route


def axis(name, sign="+", **kw):
    drive = dict(basis="rail and cylinder", axis=name, extends_toward="+", rail_mm=[-80, 80],
                 carriage_mm=[-10, 10], retracted_tip_mm=0, mating_face_mm=50, projection_mm=0,
                 stroke_mm=100)
    budget = dict(basis="test", guide_error_mm=.1, guide_reserve_mm=.1, drive_error_mm=.1,
                  retract_reserve_mm=.1, extend_reserve_mm=.1, stop_errors_mm={})
    return dict(drive=drive, positive=sign, budget=budget, basis="oriented at pickup",
                control="continuous") | kw


def stages(**kw):
    return dict(axes=dict(X=axis("Z"), Z=axis("Y", "-"))) | kw


def test_unconfirmed_drive_is_not_a_clear_path_and_position_control_is_separate():
    m = stages()
    m["axes"]["X"].update(control="indexed", holds_mm=[0, 12])
    m["axes"]["Z"].update(control="unknown", budget=None)
    model = RouteMechanism(**m)
    pts = [(0, 0, 0), (6, 0, 0), (6, 0, 40), (0, 0, 40)]
    r = review_axes(model, pts)
    assert r["issues"] == ["X:unsupported_hold"]
    assert r["axes"]["X"]["unsupported_waypoints"] == [1, 2]
    assert r["axes"]["Z"]["offsets_mm"] == [0, 0, -40, -40]
    assert set(r["missing"]) == {"Z:holding_positions", "Z:axis_budget"}
    assert review_axes(model, pts[::3])["status"] == "unresolved"
    assert "simultaneous_axes:0" in review_axes(model, pts[::2])["issues"]


def test_nominal_stroke_is_not_remaining_travel():
    m = RouteMechanism(**stages())
    def at(z):
        return review_axes(m, [(0, 0, 0), (0, 0, z)])
    assert at(49.8)["status"] == "clear"
    assert at(50)["issues"] == ["Z:axis_budget_insufficient"]
    assert "Z:requested_beyond_stroke" in at(51)["issues"]
    assert at(51)["axes"]["Z"]["travel"]["offset_margins_mm"] == [-1, 50]


def scene(x=3, follows=("Z",), bodies=1):
    cfg = route(lift=dict(axis="+X", increment_mm=6, steps=1))
    stop = cfg["obstacles"]["stop"]
    stop["drive_from_obstacle_mm"] = translate(100, 0, 0)
    follower = dict(source=stop["source"], basis="parent slide", follows=follows, bodies=bodies,
                    drive_from_member_mm=translate(x, 0, 0))
    cfg.update(mechanism=stages(members=dict(plate=follower)))
    return JawRoute(**cfg)


def check(req, solids):
    cube = box(0, 0, 0, 1, 1, 1)
    return review_route(req, {"Product": cube}, {"stop": cube}, "a"*64, members={"plate": solids})


def test_parent_carriage_moves_with_traverse_but_not_during_lift():
    pytest.importorskip("OCP")
    part = box(0, 0, 0, 1, 1, 1)
    report = check(scene(), part)
    assert report["clear_indices"] == [0]
    lift = report["paths"][1]
    assert lift["waypoints_clear"] and lift["status"] == "blocked"
    pair, = [p for p in lift["group_checks"] if p["status"] == "blocked"]
    assert pair["witness"]["segment"] == 0 and pair["relative_to"] == "Z"
    assert pair["witness"]["obstacle"] == "member:plate"
    assert pair["points_mm"] == [(0, 0, 0), (6, 0, 0), (6, 0, 0), (0, 0, 0)]
    assert lift["length_mm"] == 52
    assert check(scene(follows=("Z", "X")), part)["clear_indices"] == [0, 1]


def test_rigid_group_allows_seated_faces_but_rejects_interpenetration_and_missing_body():
    pytest.importorskip("OCP")
    cube = box(0, 0, 0, 1, 1, 1)
    part = scene(x=1, follows=("X", "Z"), bodies=2)
    with pytest.raises(ValueError, match="incomplete"):
        check(part, cube)
    assert check(part, [cube, box(1, 0, 0, 1, 1, 1)])["clear_indices"] == [0, 1]
    bad = check(part, [cube, box(-.5, 0, 0, 1, 1, 1)])
    assert bad["rigid_overlaps"] and not bad["clear_indices"]
    assert not bad["motion_authorized"]


def test_registration_requires_consistent_axes_and_occurrences():
    with pytest.raises(ValidationError, match="missing mechanism axis"):
        JawRoute(**route(mechanism=stages(axes={"Z": axis("Y")})))
    with pytest.raises(ValidationError, match="different stage axis"):
        RouteMechanism(**stages(axes={"Z": axis("Y"), "X": axis("Y")}))
    with pytest.raises(ValidationError, match="including zero"):
        RouteMechanism(**stages(axes={"Z": axis("Y", control="indexed", holds_mm=[5])}))
    with pytest.raises(ValidationError, match="undeclared"):
        scene(follows=["Y"])


def test_exact_indexed_hold_is_not_lost_to_binary_step_multiplication():
    pytest.importorskip("OCP")
    req = scene(x=12)
    req.lift.increment_mm = .1
    req.lift.steps = 3
    req.mechanism.axes["X"] = RouteMechanism(**stages(axes={
        "X": axis("Z", control="indexed", holds_mm=[0, .3])})).axes["X"]
    result = check(req, box(0, 0, 0, 1, 1, 1))
    assert result["clear_indices"] == [0, 3]
    assert result["paths"][3]["lift_mm"] == .3
