import asyncio
import base64
import hashlib

import pytest

from cadmcp.end_clearance import EndClearance, solve
from cadmcp.gateway import server
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.end_clearance import fit
from cadmcp.learn.step_pair import _bounds
from test_guide_travel import box


@pytest.fixture
def ends(svc, monkeypatch):
    pytest.importorskip("OCP")
    monkeypatch.setattr(server, "_svc", svc)
    svc.change_begin("EndGap")
    shapes = dict(Lower=box(0, 0, -3, 5, 3, 3), Upper=box(0, 0, 40, 5, 3, 2),
                  Leaf=box(0, 0, 0, 4, 3, 40), Fitting=box(4, 0, 1, 2, 2, 4),
                  Center=box(4, 0, 16, 1, 2, 8))
    _, data = _roundtrip(shapes)
    path = svc._session().work/"ends.step"
    path.write_bytes(data)
    request = EndClearance(basis="test", scene=dict(file=str(path), sha256=hashlib.sha256(data).hexdigest()),
        axis="Z", low_stop="Lower", high_stop="Upper", bounds_mm={k: _bounds(v) for k, v in shapes.items()},
        clearance_mm=.2, loss_mm=.1, increment_mm=.5, max_inset_mm=1., export_trial=True,
        members=[dict(body="Leaf", stations_mm=[8., 32.], guard_mm=2., low_followers=["Fitting"])])
    return request, data


def test_two_sections_leave_middle_unchanged(ends):
    req, _ = ends
    result = asyncio.run(server.mcp.call_tool("cad_fit_end_clearance", dict(
        request=req.model_dump(mode="json")))).structured_content
    assert result["ok"] and result["summary"]["reopened"]["overlaps"] == 0
    item = result["members"]["Leaf"]
    assert item["middle_verified"] and item["length_mm"] == pytest.approx(39.)
    assert item["gaps_mm"] == pytest.approx([.5, .5])
    assert item["net_min_mm"] == pytest.approx(.4)
    trial = result["trial"]
    assert hashlib.sha256(base64.b64decode(trial["step_base64"])).hexdigest() == trial["sha256"]
    assert trial["bounds_mm"]["Fitting"][0][2] == pytest.approx(1.5)
    assert trial["bounds_mm"]["Center"][0][2] == pytest.approx(16.)
    assert not result["production_release"] and not result["motion_verified"]


def test_uses_worse_end_and_strict_threshold(ends):
    req, _ = ends
    req.clearance_mm = .4
    boxes = dict(req.bounds_mm, Lower=((0, 0, -3), (5, 3, -.75)))
    edits, plan = solve(req, req.members[0], boxes)
    assert plan["inset_mm"] == 1
    assert edits[0].high_shift_mm == edits[1].low_shift_mm == 0
    req.max_inset_mm = .8
    with pytest.raises(ValueError, match="maximum"):
        solve(req, req.members[0], boxes)


def test_reject_wrong_station_or_binding(ends):
    req, data = ends
    with pytest.raises(ValueError, match="digest"):
        fit(req, data+b" ")
    req.members[0].stations_mm = (6., 9.)
    with pytest.raises(ValueError, match="preserved band"):
        solve(req, req.members[0], req.bounds_mm)
    with pytest.raises(ValueError, match="distinct"):
        EndClearance(**{**req.model_dump(), "high_stop": "Fitting"})


def test_blocks_follower_collision(ends):
    req, data = ends
    req.max_inset_mm = req.increment_mm = 12.
    req.members[0].stations_mm = (10., 30.)
    with pytest.raises(ValueError, match="new or increased"):
        fit(req, data)
