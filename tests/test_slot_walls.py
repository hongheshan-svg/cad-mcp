from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace as NS

import pytest

from cadmcp.adapters.solidworks.adapter import SolidWorksAdapter
from cadmcp.errors import CadError, CHECKS_NOT_PASSED, TARGET_BUSY
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.slot_walls import match_slot_walls, slot_wall_plan
from test_hole_walls import _slot as _geometry


def _slot():
    faces = _geometry()
    for i in (2, 6):
        faces[i]["normal"] = [1, 0, 0]
        faces[i+1]["normal"] = [-1, 0, 0]
    faces[-1]["normal"] = [0, 0, 1]
    return faces


def _spec():
    return PartSpec(name="Slide", part_no="Trial", title="Test", material="AL6061",
                    base=dict(type="extrude", profile=dict(shape="rect", width=40, height=50), thickness=10),
                    features=[dict(feature="pocket", name="Seat", face="top", depth=6.4,
                                   profile=dict(shape="slot", center=[0, 6.85], width=11, length=24.7, angle=90)),
                              dict(feature="hole", name="Slots", face="top", type="slot", depth="through",
                                   size=6.6, slot_length=13.7, slot_angle=90, at=3.6, positions=[[0, 6.85]])])


def _edge(arc=None, line=None):
    if arc:
        params = [v/1000 for v in arc["center_mm"]] + [0, 0, 1, arc["diameter_mm"]/2000]
        return NS(GetCurve=lambda: NS(IsCircle=lambda: True, CircleParams=params))
    return NS(GetCurve=lambda: NS(IsCircle=lambda: False, IsLine=lambda: True),
              GetStartVertex=lambda: NS(GetPoint=lambda: [v/1000 for v in line[0]]),
              GetEndVertex=lambda: NS(GetPoint=lambda: [v/1000 for v in line[1]]))


def _face(row):
    surface = NS(IsPlane=lambda: row["kind"] == "plane", IsCylinder=lambda: row["kind"] == "cylinder",
                 CylinderParams=[row.get("diameter_mm", 0)/2000])
    return NS(Normal=row.get("normal"), GetSurface=lambda: surface, FaceInSurfaceSense=lambda: row.get("reversed", False),
              GetArea=lambda: row["area_mm2"]/1e6,
              GetEdges=lambda: [_edge(arc=a) for a in row["arcs"]] + [_edge(line=l) for l in row["lines"]])


def test_slot_wall_matching_is_unique_and_does_not_claim_neighbor_faces():
    plan = slot_wall_plan(resolve_part(_spec()))
    faces = _slot()
    assert match_slot_walls(plan, [*reversed(faces), dict(kind="other")])["matched_faces"] == 9
    for bad in (faces[:-1], [*faces, faces[0]], [dict(faces[0], reversed=False), *faces[1:]]):
        with pytest.raises(ValueError, match="Slots"):
            match_slot_walls(plan, bad)
    with pytest.raises(ValueError, match="distinct"):
        match_slot_walls(plan+deepcopy(plan), faces)
    rims = [dict(radius_mm=f["diameter_mm"]/2, axis=[0, 0, 1],
                 circular_rims=[dict(center_mm=a["center_mm"], radius_mm=a["diameter_mm"]/2) for a in f["arcs"]])
            for f in faces if f["kind"] == "cylinder"]
    assert match_slot_walls(plan, rims, rims_only=True)["status"] == "rims_only"
    with pytest.raises(ValueError):
        match_slot_walls([dict(plan[0], depth_mm=6.3)], rims, rims_only=True)


@pytest.mark.parametrize("fault", [None, "floor", "down", "out", "missing", "line", "stale", "loaded", "first_build", "open_before"])
def test_saved_part_restored_on_slot_mismatch(tmp_path, fault):
    spec = _spec()
    path = tmp_path / "Slide.SLDPRT"
    if fault != "first_build":
        path.write_bytes(b"original")
    rows = _slot()
    if fault in ("floor", "first_build"):
        rows[-1]["area_mm2"] += 1
    if fault == "down":
        rows[-1]["normal"] = [0, 0, -1]
    if fault == "out":
        rows[2]["normal"] = [-1, 0, 0]
    if fault == "missing":
        rows[6].pop("normal")
    if fault == "line":
        rows[2]["lines"].pop()
    if fault == "stale":
        rows[0]["arcs"][0]["center_mm"][2] += .3
    events = []
    body = NS(GetFaces=lambda: [_face(f) for f in rows])
    saved = NS(model=NS(GetBodies2=lambda *_: [body]), _qi=lambda obj, _: obj, _k=lambda _, default: default)

    def build(*args):
        path.write_bytes(b"new")
        return NS(model=NS(GetTitle=lambda: "Slide"), readback={}, saved_path=path), {}

    def reopen(file, *, close_after):
        assert close_after and file == path
        events.append("reopened")
        return nullcontext(saved)

    adapter = object.__new__(SolidWorksAdapter)
    adapter.__dict__.update(templates={}, holes_via="cut", ext={"part": ".SLDPRT"}, _builds=0,
                            _recycle_if_needed=lambda: None, _observe_project_memory=lambda: None,
                            _close_opened_documents=nullcontext, _run=build, _native_document=reopen,
                            sw=NS(CloseDoc=lambda _: events.append("closed"),
                                  GetOpenDocumentByName=lambda _: saved if fault == "open_before" or (events and fault == "loaded") else None))
    if fault:
        with pytest.raises(CadError) as exc:
            adapter.build_part(spec, resolve_part(spec), tmp_path)
        if fault == "open_before":
            assert exc.value.code == TARGET_BUSY and not events and path.read_bytes() == b"original"
            return
        assert exc.value.code == CHECKS_NOT_PASSED
        if fault == "first_build":
            assert not path.exists()
        else:
            assert path.read_bytes() == b"original"
    else:
        result = adapter.build_part(spec, resolve_part(spec), tmp_path)
        assert result.measured["saved_slot_walls"]["matched_faces"] == 9
        assert path.read_bytes() == b"new"
    assert events == (["closed"] if fault == "loaded" else ["closed", "reopened"])


def test_preflight_uses_the_same_slot_targets_without_native_measurements():
    from cadmcp.gateway.drawing_pool import DrawingJob
    from cadmcp.gateway.service import CadService
    from cadmcp.gateway.sw_preflight import preflight

    spec = _spec()
    job = DrawingJob(part=spec, drawing=dict(model=spec.name))
    result = preflight(CadService, [job], None, None, 25)
    part = result["documents"][0]
    assert part["saved_slot_wall_plan"] == slot_wall_plan(resolve_part(spec))
    assert len(part["saved_slot_wall_plan"]) == 1 and not result["native_executed"]
