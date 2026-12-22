import hashlib
import math

import pytest
from pydantic import ValidationError

from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
from cadmcp.learn.seated_rotation import SeatedRotation, check_seated_rotation, inspect_seated_rotation
from cadmcp.learn.step_pair import _bounds, _mounted


def fixture(shift=0., angle=2., extra=False, orientation=False):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from cadmcp.learn.channel_export import _solid
    from cadmcp.learn.spacer_fit import _box
    from cadmcp.learn.step_access import _cylinder

    def cylinder(radius):
        return _cylinder([0., 0., 0.], [0., 0., 1.], radius, -4., 0.)

    def join(a, b):
        return _solid(BRepAlgoAPI_Fuse(a, b).Shape())

    floor = _solid(BRepAlgoAPI_Cut(_box((-9., -9., -3.), (9., 9., 0.)), cylinder(2.5)).Shape())
    seat = join(floor, _box((-9., 3.5, 0.), (9., 9., 5.)))
    shaft = join(_box((-6., -3., 0.), (6., 3., 5.)), cylinder(2.+shift))
    parts = {"seat": seat, "shaft": shaft}
    if extra:
        parts.update(arm=_box((11., -.4, 8.), (12., .4, 10.)),
                     post=_box((7.7, 7.7, 8.), (8.5, 8.5, 10.)))
    origin = [0., 0., 0.]
    axis = [0., 0., 1.]
    if orientation:
        origin = [30., -50., 130.]
        axis = [1., 0., 0.]
        pose = matmul(translate(*origin), rotate_xyz(0., 90., 0.))
        parts = {k: _mounted(s, pose[:3]) for k, s in parts.items()}
    request = dict(basis="test", sha256="a"*64, seat="seat", shaft="shaft", axis=axis,
                   shoulder_mm=origin, half_angle_deg=angle, required_gap_mm=.1, loss_mm=.05,
                   bounds_mm={k: _bounds(v) for k, v in parts.items()})
    return request, parts


@pytest.mark.parametrize("orientation", [False, True])
def test_shoulder_contact_excluded_without_skipping_bore(orientation):
    q, shapes = fixture(orientation=orientation)
    result = check_seated_rotation(q, shapes)
    assert result["status"] == "hold" and not result["motion_authorized"]
    assert result["sweep"] == "clear"
    assert result["nominal_contact_mm2"] == pytest.approx(72.-math.pi*2.5**2)
    pilot, head = result["checks"]
    assert pilot["region"] == "pilot" and head["region"] == "shoulder"
    assert all(r["gap_lower_mm"] >= .1 for r in [pilot, head])
    assert pilot["poses"][0]["gap_mm"] == pytest.approx(.5)
    assert head["poses"][0]["gap_mm"] == pytest.approx(.5)


def test_interference_and_missed_clearance_are_separate():
    q, parts = fixture(angle=8.)
    r = check_seated_rotation(q, parts)
    assert r["sweep"] == "insufficient"
    assert r["checks"][1]["witness"]["overlap_mm3"] > 0.
    q, parts = fixture(shift=.42)
    r = check_seated_rotation(q, parts)
    assert r["checks"][0]["witness"]["overlap_mm3"] == 0.
    assert r["sweep"] == "insufficient"
    q, parts = fixture(shift=.6)
    r = check_seated_rotation(q, parts)
    assert r["sweep"] == "initial_overlap" and r["initial_overlap_mm3"] > 0.


def test_middle_of_arc_and_budget():
    from cadmcp.learn.seated_rotation import _arc

    q, shapes = fixture(angle=90., extra=True)
    row = _arc(SeatedRotation(**q), shapes["arm"], shapes["post"])
    assert min(p["gap_mm"] for p in row["poses"]) > .15
    assert row["status"] == "insufficient" and row["witness"]["angle_deg"] == 45.
    q.update(budget=1)
    assert _arc(SeatedRotation(**q), shapes["arm"], shapes["post"])["status"] == "unresolved"


def test_reopen_rotated_step_and_bind_all_solids():
    from cadmcp.learn.bench_export import _roundtrip

    q, parts = fixture(extra=True, orientation=True)
    _, data = _roundtrip(parts)
    with pytest.raises(ValueError, match="hash"):
        inspect_seated_rotation(data, q)
    q["sha256"] = hashlib.sha256(data).hexdigest()
    assert inspect_seated_rotation(data, q)["ignored"] == ["arm", "post"]
    q.update(attachments=["arm"], neighbors=["post"])
    r = inspect_seated_rotation(data, q)
    assert len(r["checks"]) == 5 and not r["ignored"]
    assert r["sweep"] == "clear"
    q["bounds_mm"]["arm"] = q["bounds_mm"]["post"]
    with pytest.raises(ValueError, match="bind"):
        inspect_seated_rotation(data, q)


def test_invalid_axis_contact_and_ownership():
    q, parts = fixture()
    for change in (dict(axis=[0., 0., 0.]), dict(neighbors=["seat"]), dict(attachments=["extra"]),
                   dict(half_angle_deg=181.), dict(budget=0)):
        with pytest.raises(ValidationError):
            SeatedRotation.model_validate(dict(q, **change))
    with pytest.raises(ValueError, match="bearing face"):
        check_seated_rotation(dict(q, shoulder_mm=[0., 0., .02]), parts)


def test_gateway_can_register_tools_without_loading_geometry_kernel():
    import subprocess
    import sys
    from pathlib import Path

    code = ("import sys; sys.path.insert(0, sys.argv[1]); sys.modules['OCP'] = None; "
            "from cadmcp.gateway import server; assert callable(server.cad_check_seated_rotation)")
    subprocess.run([sys.executable, "-c", code, str(Path(__file__).resolve().parents[1]/"src")],
                   timeout=60, check=True)
