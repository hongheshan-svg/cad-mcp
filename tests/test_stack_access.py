import pytest

from cadmcp.learn.stack_access import _hit, _mouth, check_stack_access
from cadmcp.learn.stack_fit import StackStudy, _pose
from test_stack_fit import study


def manifest():
    data = study().model_dump()
    data["parts"].append(dict(role="shim", id="S", file="shim.step", sha256="a"*64))
    data["access"] = dict(upper_diameter_mm=6, upper_reach_mm=15,
                          lower_diameter_mm=10, lower_reach_mm=100, shim_bore_mm=6.4)
    return data


@pytest.mark.parametrize("fault", ["no_access", "no_shim", "growth", "negative", "nan"])
def test_access_contract(fault):
    data = manifest()
    if fault == "no_access":
        data.pop("access")
    elif fault == "no_shim":
        data["parts"].pop()
    elif fault == "growth":
        data["parts"][-1]["growth_mm"] = (1, 0, 0, 0)
    else:
        data["access"]["upper_diameter_mm"] = -2 if fault == "negative" else float("nan")
    with pytest.raises(ValueError):
        StackStudy.model_validate(data)


def geometry():
    rims = [((0, 0, z), (0, 0, 1), r) for z, r in [(0, 3.3), (5.2, 3.3), (5.2, 5.5), (12, 5.5)]]
    walls = [dict(face=face, edges=i, opposite=i^1, length_mm=5.2 if i < 2 else 6.8)
             for i, face in enumerate([1, 2, 2, 3])]
    return rims, walls


def test_verify_common_shoulder_before_claiming_upper_mouth():
    geo = geometry()
    assert _mouth(geo, (0, 0), 0, 12, 6.6)["depth_mm"] == 6.8
    geo[1][2]["face"] = 9
    with pytest.raises(ValueError, match="shoulder"):
        _mouth(geo, (0, 0), 0, 12, 6.6)


def test_placed_obstacles_and_reach():
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from cadmcp.learn.step_pair import _bounds
    from test_step_access import _plate

    class Cache(dict):
        pass

    study = StackStudy.model_validate(manifest())
    cache = Cache(S=_plate(-1.5, 3, 3.2),
                  A=BRepPrimAPI_MakeBox(gp_Pnt(-8, -8, -50), 16, 16, 10).Shape(),
                  X=BRepPrimAPI_MakeBox(gp_Pnt(-8, -8, 0), 16, 16, 12).Shape())
    cache.geometry = dict(C=geometry(), S=([((0, 0, z), (0, 0, 1), 3.2) for z in (-1.5, 1.5)],
                                          [dict(length_mm=3)]*2))
    bounds = {k: _bounds(v) for k, v in cache.items()}
    bounds["B"] = ((400, 400, 0), (410, 410, 1))
    poses = {k: _pose(0, (0, 0), (0, 0), 0) for k in ("A", "B")}
    poses.update(C=_pose(1, (0, 0), (15, 0), 0), X=_pose(3, (0, 0), (15, 0), 12))
    sol = dict(poses=poses, summary={})
    plates = {"C": ([(0, 0)], [(0, 15)], 0, 12)}
    result = check_stack_access(study, [sol], cache, {k: k for k in cache.geometry|cache}, bounds, plates)
    assert result["upper_mouth_fit"] and not result["production_release"]
    upper, seat, lower = sol["access_checks"]
    assert upper["status"] == lower["status"] == "blocked"
    assert seat["status"] == "separated"
    assert lower["checks"][0]["first_overlap_mm"] == pytest.approx(37, abs=1e-5)
    assert sol["summary"]["order_candidates"] == [dict(fasten_first="C", install_after="X", verified=False)]
    study.access.lower_reach_mm = 15
    study.access.upper_diameter_mm = 11
    report = check_stack_access(study, [sol], cache, {k: k for k in cache.geometry|cache}, bounds, plates)
    assert not report["upper_mouth_fit"]
    assert sol["access_checks"][-1]["status"] == "separated"
    assert _hit(cache["X"], cache["A"], 0, -1)["status"] == "separated"
