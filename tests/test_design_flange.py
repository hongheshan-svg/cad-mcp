import asyncio
from hashlib import sha256

import pytest
from pydantic import ValidationError

from cadmcp.design_flange import design_flange
from cadmcp.stepped_flange import FlangeDesign
from test_captive_joint import bodies, fit


def request(plate, insert, **changes):
    def ref(name, raw):
        return dict(file=name+".step", sha256=sha256(raw).hexdigest())

    opts = dict(project="Fixture", part_no="Trial", basis="mock requirements", material="SUS304",
                center_mm=(0, 0), minimum_rim_mm=6, minimum_between_mm=1, radial_loss_mm=.2,
                outer_limit_mm=125, outer_increment_mm=1, outer_pm_mm=.05, chamfer_mm=1,
                mounting_depth_pm_mm=.05, minimum_mount_web_mm=7, thickness_step_mm=.5,
                thickness_limit_mm=22, minimum_projection_mm=18, insert_length_pm_mm=.1,
                mounting_thread="M10",
                joint=dict(plate=ref("plate", plate), insert=ref("insert", insert),
                           plate_inward="+Z", head_to_stem="+Z", axial_demand_mm=.5,
                           radial_demand_mm=.5, fit=fit()))
    return FlangeDesign(**dict(opts, **changes))


def test_no_reference_design(bodies):
    plate, insert = bodies[:2]
    with pytest.raises(ValidationError):
        request(plate, insert, source="previous.step")
    r = design_flange(request(plate, insert, export_step=True), plate, insert)
    assert not r["issues"] and r["trial_index"] == 0
    assert r["trial"]["part"]["part_no"] == "Trial-D1"
    dims = r["trial"]["part"]["parameters"]
    assert dims == dict(Outer=111, Height=20.5, PitchX=60, PitchY=50, EdgeC=1, Pilot=11,
                        Head=18, HeadDepth=11, Socket=46.3, Bore=29.3, SocketDepth=10.2)
    assert r["joint"]["diagnostic"]["solids"] == 3 and r["trial"]["diagnostic"]["readback"]["matched"]
    assert r["candidates"][0]["sweep"]["clear"]
    assert not any(r[k] for k in ["thread_confirmed", "production_release", "purchase_authorized"])
    assert not r["selection_review"]["preferred"]


@pytest.mark.parametrize(("kwargs", "reason"), [
    ({"mounting_thread": None}, "mounting_evidence_missing"),
    ({"mounting_thread": "M8"}, "mounting_requirement_mismatch"),
    ({"minimum_projection_mm": 24}, "short_projection"),
    ({"outer_limit_mm": 111}, "outer_envelope"),
    ({"thickness_limit_mm": 20.5}, "thickness_envelope"),
])
def test_refuse_unverified_dimensions(bodies, kwargs, reason):
    a, b = bodies[:2]
    r = design_flange(request(a, b, **kwargs), a, b)
    assert reason in r["candidates"][0]["issues"]
    assert r["trial"] is None and "joint" not in r


def cut(plate, points):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from OCP.TopAbs import TopAbs_SOLID
    from cadmcp.learn.bench_export import _roundtrip
    from cadmcp.learn.locator_walls import _items
    from cadmcp.learn.step_pair import _read
    body = _read(plate)
    for x, y in points:
        bit = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(x, y, -1), gp_Dir(0, 0, 1)), 4.25, 17).Shape()
        body, = _items(BRepAlgoAPI_Cut(body, bit).Shape(), TopAbs_SOLID, "Solid")
    return _roundtrip({"Plate": body})[1]


def test_blank_with_cutout_and_multiple_groups(bodies):
    a, b = bodies[:2]
    other = cut(a, [(x, y) for x in (-43, 43) for y in (-31, 31)])
    result = design_flange(request(other, b, outer_limit_mm=150), other, b)
    assert result["issues"] == ["ambiguous_mount"] and result["trial"] is None
    opening = cut(a, [(45, 0)])
    result = design_flange(request(opening, b), opening, b)
    assert "partial_support_flange_plate" in result["issues"] and result["trial"] is None


def test_design_route_and_digest(svc, tmp_path, bodies):
    from cadmcp.gateway.server import init
    api = init(svc)
    ws = tmp_path/"ws"
    ws.mkdir(exist_ok=True)
    q = request(*bodies[:2])
    for ref, data in zip((q.joint.plate, q.joint.insert), bodies[:2]):
        ref.file = str(ws/ref.file)
        (ws/ref.file).write_bytes(data)

    async def run():
        name = "cad_design_captive_flange"
        plan = await api.call_tool("cad_plan_workflow", dict(specs=[], activities=["captive-flange"]))
        assert name in plan.structured_content["activities"]["suggested_tools"]
        docs = await api.call_tool("cad_get_workflow", dict(topics=plan.structured_content["topics"]))
        assert name in str(docs.structured_content)
        args = dict(request=q.model_dump(mode="json"))
        r = (await api.call_tool(name, args)).structured_content
        assert r["ok"] and r["trial"]["drawing"]["title_block"]["designer"] == "AI"
        (ws/"plate.step").write_bytes(b"changed")
        assert "error" in (await api.call_tool(name, args)).structured_content
    asyncio.run(run())
