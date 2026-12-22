from contextlib import nullcontext
import math
from types import SimpleNamespace as NS

import pytest

from cadmcp.adapters.solidworks.adapter import SolidWorksAdapter
from cadmcp.drill_walls import drill_wall_plan, match_drill_walls
from cadmcp.errors import CadError, CHECKS_NOT_PASSED
from cadmcp.ir.resolve import resolve_part
from test_drill_breakthrough import _pin


def _model(side):
    if not side:
        return _pin(drill_point_angle=90)
    return _pin(face="back", type="tapped", size="M6", depth=16.4, thread_depth=13,
                positions=[[0, 6]], drill_point_angle=90, drill_point_breakthrough=False,
                pilot_depth_tolerance=dict(lower=-.15, upper=.15))


def _faces(side, fault):
    axis = [0, 1, 0] if side else [0, 0, 1]
    radius, depth = (2.5, 16.4) if side else (2.3, 12.75)
    if fault == "stale":
        depth -= .3

    def edge(offset, r):
        center = [0, 15-offset, 6] if side else [0, 0, 13.5-offset]
        params = [v/1000 for v in center] + axis + [r/1000]
        return NS(GetCurve=lambda: NS(IsCircle=lambda: True, CircleParams=params),
                  GetStartVertex=lambda: None, GetEndVertex=lambda: None,
                  GetTwoAdjacentFaces2=lambda: ())

    start, bottom = edge(0, radius), edge(depth, radius)
    if fault == "split":
        bottom.GetEndVertex = lambda: object()
    cylinder = NS(IsCylinder=lambda: True, IsCone=lambda: False, CylinderParams=[radius/1000])
    wall = NS(GetSurface=lambda: cylinder, GetArea=lambda: 2*math.pi*radius*depth/1e6,
              FaceInSurfaceSense=lambda: True, GetEdges=lambda: [bottom, start])
    rims = [bottom] if side else [edge(13.5, 1.45 if fault == "exit" else 1.55), bottom]
    area = math.pi*math.sqrt(2)*(radius**2 - (0 if side else 1.55**2))
    cone = NS(GetSurface=lambda: NS(IsCone=lambda: True, IsCylinder=lambda: False),
              GetArea=lambda: (area + (fault == "area"))/1e6,
              FaceInSurfaceSense=lambda: fault != "external", GetEdges=lambda: rims)
    if fault != "disconnected":
        bottom.GetTwoAdjacentFaces2 = lambda: [wall, cone]
    return [wall, cone] + ([wall] if fault == "duplicate" else [])


@pytest.mark.parametrize("side", [True, False])
@pytest.mark.parametrize("fault", [None, "stale", "duplicate", "disconnected", "area", "external", "split"])
def test_reopen_checks_drill_and_restores_on_failure(tmp_path, side, fault):
    spec = _model(side)
    path = tmp_path / (spec.name + ".SLDPRT")
    path.write_bytes(b"old")
    body = NS(GetFaces=lambda: _faces(side, fault))
    saved = NS(model=NS(GetBodies2=lambda *_: [body]), _qi=lambda obj, _: obj, _k=lambda _, default: default)

    def build(*args):
        path.write_bytes(b"new")
        return NS(model=NS(GetTitle=lambda: spec.name), readback={}, saved_path=path), {}

    adapter = object.__new__(SolidWorksAdapter)
    adapter.__dict__.update(templates={}, holes_via="cut", ext={"part": ".SLDPRT"}, _builds=0,
                            _recycle_if_needed=lambda: None, _observe_project_memory=lambda: None,
                            _close_opened_documents=nullcontext, _run=build,
                            _native_document=lambda *a, **kw: nullcontext(saved),
                            sw=NS(CloseDoc=lambda _: None, GetOpenDocumentByName=lambda _: None))
    if fault:
        with pytest.raises(CadError) as exc:
            adapter.build_part(spec, resolve_part(spec), tmp_path)
        assert exc.value.code == CHECKS_NOT_PASSED and path.read_bytes() == b"old"
    else:
        result = adapter.build_part(spec, resolve_part(spec), tmp_path)
        assert result.measured["saved_drill_walls"]["status"] == "matched"
        assert path.read_bytes() == b"new"


def test_wrong_exit_is_rejected_independently_of_cone_area():
    from cadmcp.adapters.solidworks.hole_faces import read_drill_walls

    body = NS(GetFaces=lambda: _faces(False, "exit"))
    saved = NS(model=NS(GetBodies2=lambda *_: [body]), _qi=lambda obj, _: obj, _k=lambda _, default: default)
    plan = drill_wall_plan(resolve_part(_model(False)))
    walls = read_drill_walls(saved, plan)
    with pytest.raises(ValueError, match="Pins"):
        match_drill_walls(plan, walls)
    assert match_drill_walls(plan, walls, rims_only=True)["status"] == "rims_only"


def test_preflight_does_not_claim_untoleranced_blind_pilots():
    from cadmcp.gateway.drawing_pool import DrawingJob
    from cadmcp.gateway.service import CadService
    from cadmcp.gateway.sw_preflight import preflight

    spec = _model(True)
    for enabled in (True, False):
        if not enabled:
            spec.features[0].pilot_depth_tolerance = None
        job = DrawingJob(part=spec, drawing=dict(model=spec.name))
        report = preflight(CadService, [job], None, None, 25)
        assert not report["native_executed"]
        part = report["documents"][0]
        assert ("saved_drill_wall_plan" in part) is enabled
        assert part.get("saved_drill_wall_plan", []) == drill_wall_plan(resolve_part(spec))
