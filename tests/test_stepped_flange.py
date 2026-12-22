import asyncio
import base64
import gzip
from hashlib import sha256

import pytest

from cadmcp.adapters.solidworks.compile import compile_drawing, compile_part
from cadmcp.detailing import plan_part_drawing
from cadmcp.errors import CadError
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.stepped_flange import SteppedFlange, part_for, plan_flange


def request_for(raw=b"", file="in.step", **changes):
    opts = dict(source=dict(file=file, sha256=sha256(raw).hexdigest()), project="Test",
                part_no="Flange", material="SUS304", basis="geometry trial",
                minimum_rim_mm=6, minimum_between_mm=1, radial_loss_mm=.2,
                outer_limit_mm=130, outer_increment_mm=2)
    return SteppedFlange(**dict(opts, **changes))


def part():
    return part_for(request_for(), dict(Outer=100, Height=24, Socket=46, Bore=30, SocketDepth=10,
                                        Pilot=11, Head=18, HeadDepth=12, EdgeC=1, PitchX=60, PitchY=50))


def test_diameter_parameter_and_standard_clearance():
    spec = part()
    spec.parameters["Pilot"] = 12.5
    model = resolve_part(spec)
    assert model.holes[1].drill == 12.5
    assert model.holes[1].instances[0].normal == (0, 0, -1)
    rims, = [op for op in compile_part(spec, model) if op.op == "select_edges_at"]
    assert rims.args["exact"] and rims.args["arc_count"] == len(rims.args["points"]) == 5
    assert any(op.args.get("diameter") == 12.5 for op in compile_part(spec, model))
    with pytest.raises(CadError, match="explicit pilot"):
        compile_part(spec, model, holes_via="wizard")
    spec.features[1].size = "M10"
    assert not spec.features[1].has_explicit_pilot()
    assert resolve_part(spec).holes[1].drill == 11
    spec.features[1].size = 12.5
    assert resolve_part(spec).holes[1].drill == 12.5


@pytest.fixture(scope="module")
def source():
    pytest.importorskip("OCP")
    from cadmcp.learn.bench_export import _roundtrip
    from cadmcp.learn.stepped_flange import replay
    return _roundtrip({"Reference": replay(resolve_part(part()))})[1]


@pytest.mark.parametrize("axes", [
    [[0, 0, -1, 41], [1, 0, 0, 22], [0, -1, 0, 0]],
    [[1, 0, 0, -7], [0, 0, 1, 12], [0, -1, 0, 35]],
    [[1, 0, 0, 20], [0, -1, 0, 50], [0, 0, -1, 15]],
])
def test_registered_flange(source, axes):
    from cadmcp.learn.step_pair import _mounted, _read
    from cadmcp.learn.stepped_flange import compare, extract, replay
    body, _, params = extract(_mounted(_read(source), axes))
    assert params == part().parameters
    assert compare(body, replay(resolve_part(part())))["matched"]


def test_rim_deduction_requires_five_distinct_circles(source):
    from cadmcp.learn.step_pair import _read, _volume
    from cadmcp.learn.stepped_flange import replay
    spec = part()
    model = resolve_part(spec)
    assert model.volume_mm3 == pytest.approx(_volume(_read(source)), abs=1e-5)
    spec.features[-1].points = spec.features[-1].arc_points
    spec.features[-1].arc_points = []
    incomplete = resolve_part(spec)
    assert incomplete.volume_mm3 > model.volume_mm3
    with pytest.raises(ValueError, match="circular edges"):
        replay(incomplete)


def test_extra_cut_is_detected(source):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from cadmcp.learn.bench_export import _roundtrip
    from OCP.TopAbs import TopAbs_SOLID
    from cadmcp.learn.locator_walls import _items
    from cadmcp.learn.step_pair import _read
    cut = BRepPrimAPI_MakeBox(gp_Pnt(34, -2, 20), 4, 4, 6).Shape()
    solid, = _items(BRepAlgoAPI_Cut(_read(source), cut).Shape(), TopAbs_SOLID, "Solid")
    raw = _roundtrip({"Modified": solid})[1]
    with pytest.raises(ValueError, match="differs from STEP"):
        plan_flange(request_for(raw), raw)


def test_limits_and_wrong_export(source):
    blocked = plan_flange(request_for(source, minimum_between_mm=9, outer_limit_mm=108), source)
    assert blocked["issues"] == ["fixed_pattern_land", "outer_envelope"]
    assert blocked["trial"] is None
    r = plan_flange(request_for(source), source, source)
    assert r["issues"] == ["built_mismatch"]
    assert r["export_check"]["source_only_mm3"] and not r["export_check"]["rebuilt_only_mm3"]
    assert r["candidate_outer_mm"] == 112
    assert r["trial"]["rim_mm"] == pytest.approx(56 - 1525**.5 - 10.2)
    assert not r["production_release"] and not r["strength_verified"]
    assert r["trial"]["added_volume_percent"] > 0
    model = resolve_part(PartSpec(**r["trial"]["part"]))
    plan = plan_part_drawing(DrawingSpec(**r["trial"]["drawing"]), model, frame_left_mm=25)
    labels = {d.ref: d.text for d in plan.dims}
    assert "Φ30" in labels["CenterSeat"] and "Φ18" in labels["Mounts"]
    assert plan.sections and compile_drawing(plan, "FlangeTrial.SLDPRT")


def test_gateway_and_readback(svc, tmp_path, source):
    from cadmcp.gateway.server import init
    api = init(svc)
    f = tmp_path/"ws"/"test.step"
    f.parent.mkdir(exist_ok=True)
    f.write_bytes(source)
    q = request_for(source, str(f), export_step=True).model_dump(mode="json")

    async def run():
        name = "cad_rebuild_stepped_flange"
        plan = await api.call_tool("cad_plan_workflow", dict(specs=[], activities=["stepped-flange"]))
        assert name in plan.structured_content["activities"]["suggested_tools"]
        docs = await api.call_tool("cad_get_workflow", dict(topics=plan.structured_content["topics"]))
        assert name in str(docs.structured_content)
        result = (await api.call_tool(name, dict(request=q))).structured_content
        assert result["comparison"]["matched"] and not result["issues"]
        d = result["trial"]["diagnostic"]
        out = f.with_name("out.step")
        out.write_bytes(gzip.decompress(base64.b64decode(d["step_gzip_base64"])))
        q.update(export_step=False, built=dict(file=str(out), sha256=d["sha256"]))
        check = (await api.call_tool(name, dict(request=q))).structured_content
        assert check["export_check"]["matched"] and not check["production_release"]
        out.write_bytes(source)
        assert "error" in (await api.call_tool(name, dict(request=q))).structured_content
    asyncio.run(run())
