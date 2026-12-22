import math
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from cadmcp.learn.step_scene import AccessRelief, AccessSweep, Scene


def _spec(**changes):
    args = dict(name="gauge", part="N", diameters_mm=[9., 9.5, 10., 12.5],
                extra_radial_mm=.1, min_web_mm=1., basis="synthetic")
    return AccessRelief(**(args | changes))


@pytest.mark.parametrize("changes", [dict(diameters_mm=[]), dict(diameters_mm=[False]),
                                     dict(diameters_mm=[float("nan")]), dict(min_web_mm=0),
                                     dict(extra_radial_mm=-.1), dict(basis=" ")])
def test_invalid_request(changes):
    with pytest.raises(ValidationError):
        _spec(**changes)


@pytest.fixture
def trial():
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from cadmcp.learn.step_access import check_access
    from cadmcp.learn.step_scene import _enclosing_box

    axis = gp_Ax2(gp_Pnt(0, 0, 41), gp_Dir(0, 0, 1))
    plate = BRepPrimAPI_MakeBox(gp_Pnt(-6, -15, 42), 30, 30, 14).Shape()
    part = BRepAlgoAPI_Cut(plate, BRepPrimAPI_MakeCylinder(axis, 2.75, 16).Shape()).Shape()
    site = SimpleNamespace(plate="P", tap="B", entry_mm=(0., 0., -14.), inward=(0., 0., -1.), web_mm=14.)
    req = AccessSweep(site=0, name="gauge", plate="P", entry_mm=site.entry_mm, basis="test",
                      stroke_mm=60., radial_allowance_mm=.1,
                      sections=[dict(name="head", length_mm=5., diameter_mm=9.)])
    shapes = {"N": part}
    bounds = {"N": _enclosing_box(part)}
    parts = [SimpleNamespace(id=k, sha256="a"*64) for k in ("N", "P")]
    scene = Scene.model_construct(parts=parts, sites=[site], access_sweeps=[req], access_relief=_spec())
    rims = {"N": [((0., 0., z), (0., 0., 1.), 5.5) for z in (42, 56)]}
    walls = {"N": [dict(edges=(i,), opposite=(1-i,), length_mm=14., faces=[3, 4]) for i in range(2)]}
    access = check_access(shapes, bounds, [site], [req], set())
    return dict(scene=scene, shapes=shapes, bounds=bounds, rims=rims, walls=walls,
                checks=[dict(part="P", rim_index=i, site=0) for i in range(2)],
                wall_checks=[], access=access, failed=[], unassigned=[])


def test_variant_keeps_shared_source_and_measures_ligament(trial):
    from cadmcp.learn.step_pair import _volume
    from cadmcp.learn.step_relief import trial_relief

    initial = _volume(trial["shapes"]["N"])
    result = trial_relief(**trial)
    assert not result["production_release"] and result["unchanged_instances"] == ["P"]
    assert result["bores"][0]["shared_roles"] == [dict(part="P", site=0)]
    assert [o["status"] for o in result["options"]] == [
        "undersize", "edge_review", "web_limit", "cut_or_volume_failed"]
    candidate = result["options"][1]
    assert candidate["removed_mm3"] == pytest.approx(math.pi/4*(9.5**2-5.5**2)*14)
    assert candidate["clear_count"] == 1
    wall, = candidate["walls"]
    assert wall["distance_mm"] == pytest.approx(1.25)
    assert wall.get("midspan", wall)["segment"] == "inside_sample_no_crossing"
    assert _volume(trial["shapes"]["N"]) == pytest.approx(initial)


def test_refuse_claimed_or_unpaired_holes(trial):
    from cadmcp.learn.step_relief import trial_relief

    trial["checks"].append(dict(part="N", site=1, rim_index=1))
    assert trial_relief(**trial)["status"] == "scheduled_bore"
    trial["walls"]["N"][1]["opposite"] = (9,)
    assert trial_relief(**trial)["status"] == "unverified_through_bore"
    trial["unassigned"].append(dict(part="N"))
    assert trial_relief(**trial)["status"] == "incomplete_registration"
