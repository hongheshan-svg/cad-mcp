import asyncio
import base64
import hashlib
import math

import pytest

from cadmcp.gateway import server
from cadmcp.gateway.step_change import trial_pin_relief
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.step_pair import _bounds
from cadmcp.pin_relief import PinRelief
from test_guide_travel import box


def site_spec(axis):
    return dict(name="hole", pin="Pin", guide="Guide", support="Beam", axis="XYZ"[axis],
                diameter_mm=7., radial_budget_mm=.2, min_clearance_mm=.3,
                min_ligament_mm=1., max_wall_mm=4., breakthrough_mm=.5)


def fixture(svc, *, axis=2, reverse=False, offset=0., edge=10., depth=9., notch=False):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from cadmcp.learn.step_access import _cylinder

    def dims(z, x=0., y=0.):
        a = [x, y]
        a.insert(axis, z)
        return a

    def rod(x, r, end):
        return _cylinder(dims(0., x, 10.), dims(1.), r, -2., end)

    def slab(z, t):
        return box(*dims(z), *dims(t, 20., 20.))

    guide = BRepAlgoAPI_Cut(slab(4. if reverse else 0., 2.), rod(edge+offset, 3.5, 10.)).Shape()
    wall = slab(0. if reverse else 2., 4.)
    if notch:
        wall = BRepAlgoAPI_Cut(wall, rod(edge+4., .3, 11.)).Shape()
    bodies = dict(Pin=rod(edge, 3., depth), Guide=guide, Beam=wall)
    _, raw = _roundtrip(bodies)
    path = svc._session().work/"scene.step"
    path.write_bytes(raw)
    return PinRelief(basis="trial", scene=dict(file=str(path), sha256=hashlib.sha256(raw).hexdigest()),
                     bounds_mm={k: _bounds(v) for k, v in bodies.items()},
                     sites=[site_spec(axis)], export_trial=True)


@pytest.fixture
def session(svc, monkeypatch):
    monkeypatch.setattr(server, "_svc", svc)
    svc.change_begin("Relief")
    return svc


@pytest.mark.parametrize("axis,reverse", [(0, True), (1, False), (2, False)])
def test_reopened_trial(session, axis, reverse):
    req = fixture(session, axis=axis, reverse=reverse, edge=10.12345639)
    data = asyncio.run(server.mcp.call_tool("cad_trial_pin_relief", dict(
        request=req.model_dump(mode="json")))).structured_content
    assert data["ok"] and data["summary"]["original"]["overlaps"] == 1
    assert data["pair_count"] == 3 and data["remaining_overlaps"] == 0
    row, = data["sites"]
    assert row["direction"] == (-1 if reverse else 1)
    assert row["entry_mm"][axis] == pytest.approx(4. if reverse else 2.)
    assert row["interference_mm3"] == pytest.approx(math.pi*36)
    assert row["removed_mm3"] == pytest.approx(math.pi*49)
    assert row["residual_clearance_mm"] == pytest.approx(.3)
    trial = data["trial"]
    assert hashlib.sha256(base64.b64decode(trial["step_base64"])).hexdigest() == trial["sha256"]
    assert not data["production_release"] and not data["motion_verified"]


@pytest.mark.parametrize("options,changes,reason", [
    ({"offset": .1}, {}, "coaxial"),
    ({"edge": 4.}, {}, "ligament"),
    ({"notch": True}, {}, "ligament"),
    ({"depth": 6.3}, {}, "beyond"),
    ({}, {"max_wall_mm": 3.}, "thickness"),
    ({}, {"diameter_mm": 6.98}, "clearance"),
    ({}, {"radial_budget_mm": .21}, "clearance"),
])
def test_refuse_unsafe_assumptions(session, options, changes, reason):
    from cadmcp.errors import CadError

    req = fixture(session, **options)
    req.sites[0] = req.sites[0].model_copy(update=changes)
    with pytest.raises(CadError, match=reason):
        trial_pin_relief(session.policy, req)


def test_distinct_and_bound(session):
    from cadmcp.learn.pin_relief import relieve

    req = fixture(session)
    with pytest.raises(ValueError, match="distinct"):
        PinRelief(**{**req.model_dump(), "sites": req.sites*2})
    with pytest.raises(ValueError, match="digest"):
        relieve(req, b"wrong")
    req.export_trial = False
    assert "step_base64" not in trial_pin_relief(session.policy, req)["trial"]


@pytest.mark.parametrize("pitch", [8., 10.])
def test_later_hole_must_preserve_first_ligament(session, pitch):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from cadmcp.errors import CadError
    from cadmcp.learn.step_access import _cylinder

    bodies = dict(Guide=box(0, 0, 0, 25, 15, 2), Beam=box(0, 0, 2, 25, 15, 4))
    sites = []
    for n, x in enumerate((7., 7.+pitch)):
        axis = [x, 7., 0.]
        pin = f"Pin{n}"
        bodies[pin] = _cylinder(axis, (0, 0, 1), 3., -2., 9.)
        tool = _cylinder(axis, (0, 0, 1), 3.5, -2., 3.)
        bodies["Guide"] = BRepAlgoAPI_Cut(bodies["Guide"], tool).Shape()
        sites.append(dict(site_spec(2), name=f"hole{n}", pin=pin,
                          min_ligament_mm=.5 if n else 2.))
    _, raw = _roundtrip(bodies)
    path = session._session().work/"shared.step"
    path.write_bytes(raw)
    shared = PinRelief(basis="shared", scene=dict(file=str(path), sha256=hashlib.sha256(raw).hexdigest()),
                       bounds_mm={k: _bounds(v) for k, v in bodies.items()}, sites=sites)
    if pitch == 8.:
        with pytest.raises(CadError, match="hole0 after readback: incomplete wall or ligament"):
            trial_pin_relief(session.policy, shared)
    else:
        result = trial_pin_relief(session.policy, shared)
        assert result["summary"]["original"]["overlaps"] == 2 and result["remaining_overlaps"] == 0
