import asyncio
import hashlib

import pytest
from pydantic import ValidationError

from cadmcp.gateway import server
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.panel_insert import inspect
from cadmcp.learn.step_pair import _bounds
from cadmcp.panel_insert import PanelInsert
from test_guide_travel import box


def test_route_before_specs():
    from cadmcp.design_workflow import plan_workflow
    from cadmcp.library import Library

    advice = plan_workflow([], Library.default(), activities=["panel-insert"])
    assert "sheet-metal#穿板件与开口配合" in advice["topics"]
    assert advice["activities"]["suggested_tools"] == ["cad_check_panel_insert"]


@pytest.fixture
def scene(svc, monkeypatch):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from cadmcp.learn.channel_export import _solid

    monkeypatch.setattr(server, "_svc", svc)
    svc.change_begin("Insert")

    def make(low=False, shift=0., rear=False, lip=False):
        bodies = dict(plate=_solid(BRepAlgoAPI_Cut(
            box(0, 0, 0, 20, 20, 2), box(7, 7, -1, 6, 6, 4)).Shape()),
            latch=_solid(BRepAlgoAPI_Fuse(box(8+shift, 8, -1, 4, 4, 4),
                                         box(5+shift, 5, -1 if low else 2, 10, 10, 1)).Shape()))
        if rear:
            bodies["back"] = box(9, 9, -4, 2, 2, 2)
            if lip:
                bodies["back"] = box(12.1, 8, 4 if low else -3, 3, 4, 1)
        _, data = _roundtrip(bodies)
        f = svc._session().work/"fit.step"
        f.write_bytes(data)
        req = PanelInsert(basis="fixture", scene=dict(file=str(f), sha256=hashlib.sha256(data).hexdigest()),
                          bounds_mm={k: _bounds(v) for k, v in bodies.items()},
                          sites=[dict(panel="plate", insert="latch", axis="Z", outside="low" if low else "high",
                                      thickness_mm=2, clearance_mm=.5, loss_mm=.2, min_seat_mm2=63,
                                      rear="back" if rear else None)])
        return req, data
    return make


@pytest.mark.parametrize("low", [False, True])
def test_flange_contact_does_not_hide_wall_clearance(scene, low):
    req, _ = scene(low=low)
    result = asyncio.run(server.mcp.call_tool("cad_check_panel_insert", dict(
        request=req.model_dump(mode="json")))).structured_content
    assert result["ok"] and result["status"] == "geometry_only"
    row, = result["sites"]
    assert row["wall_gap_mm"] == pytest.approx(1.)
    assert row["seat_area_mm2"] == pytest.approx(64.)
    assert row["net_gap_mm"] == pytest.approx(.8)
    assert not row["clamp_verified"] and not result["production_release"]


def test_rear_and_boundary(scene):
    req, raw = scene(rear=True)
    req.sites[0].min_seat_mm2 = None
    req.sites[0].loss_mm = .5
    result = inspect(req, raw)
    row, = result["sites"]
    assert result["status"] == "hold"
    # The back lies inside the opening, 2 mm below and 2 mm away from the nearest rim.
    assert row["rear_measurements"]["panel"]["gap_mm"] == pytest.approx(8**.5)
    assert row["rear_measurements"]["insert"]["gap_mm"] == pytest.approx(1.)
    assert set(row["issues"]) == {"seat_requirement_missing", "rear_panel_separated",
                                  "rear_insert_separated", "insufficient_clearance"}


def test_tangent_wall_and_tiny_penetration(scene):
    req, raw = scene(shift=1.)
    row, = inspect(req, raw)["sites"]
    assert row["overlap_mm3"] == 0 and row["issues"] == ["insufficient_clearance"]
    req, raw = scene(shift=1.001)
    row, = inspect(req, raw)["sites"]
    assert row["overlap_mm3"] == pytest.approx(.008)
    assert "solid_interference" in row["issues"]


@pytest.mark.parametrize("low", [False, True])
def test_rear_trial_path_and_in_plane_loss(scene, low):
    req, raw = scene(low=low, rear=True, lip=True)
    target = dict(advance_mm=2., offsets_mm=[[-.1, 0., 0.], [-.2, 0., 0.]])
    site = dict(req.sites[0].model_dump(), rear_trial=target)
    request = PanelInsert(**{**req.model_dump(), "sites": [site]})
    row, = inspect(request, raw)["sites"]
    assert row["rear_measurements"]["signed_extreme_to_inner_mm"] == pytest.approx(2.)
    assert row["rear_measurements"]["panel"]["nearest_vector_mm"][2] == pytest.approx(-2 if low else 2)
    assert row["trial"]["paths"]["panel"]["status"] == "no_nominal_overlap"
    # The front flange extends over the lip in projection. Check the actual swept faces.
    assert row["trial"]["paths"]["insert"]["status"] == "no_nominal_overlap"
    seated, contact, clash = row["trial"]["samples"]
    assert seated["seat_mm2"] == pytest.approx(8.4)
    assert seated["insert"]["gap_mm"] == pytest.approx(.1)
    assert contact["insert"]["gap_mm"] == pytest.approx(0.)
    assert clash["insert"]["overlap_mm3"] == pytest.approx(.4)
    assert "rear_trial_interference" in row["issues"] and not row["trial"]["clamp_verified"]
    for invalid in (dict(site, rear=None), dict(site, rear_trial=dict(target, offsets_mm=[[0, 0, 1]]))):
        with pytest.raises(ValidationError, match="in-plane"):
            PanelInsert(**{**req.model_dump(), "sites": [invalid]})


def test_offset_and_wrong_registration(scene):
    req, raw = scene(shift=1.01)
    req.sites[0].min_seat_mm2 = 80
    row, = inspect(req, raw)["sites"]
    assert row["overlap_mm3"] == pytest.approx(.08)
    assert set(row["issues"]) == {"solid_interference", "insufficient_clearance", "insufficient_seat"}
    with pytest.raises(ValueError, match="digest"):
        inspect(req, raw+b" ")
    req.sites[0].thickness_mm = 3
    with pytest.raises(ValueError, match="panel faces"):
        inspect(req, raw)
    site = req.sites[0].model_dump()
    for sites in ([site, site], [dict(site, panel="latch")], [dict(site, insert="unknown")]):
        with pytest.raises(ValidationError):
            PanelInsert(**{**req.model_dump(), "sites": sites})
