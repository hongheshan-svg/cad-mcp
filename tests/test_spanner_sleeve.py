from hashlib import sha256

import anyio
import pytest

from cadmcp.gateway.server import init
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.detailing import plan_part_drawing
from cadmcp.spanner_sleeve import SpannerSleeve, plan_sleeve, _solid


def request(**changes):
    base = dict(across_mm=16, opening_min_mm=16.1, opening_max_mm=16.3, head_max_mm=6.2,
                contact_width_min_mm=9, safety="pass", residual_risk=1, total_cost_minor=2300,
                manufacturing_difficulty=1, installation_difficulty=2, basis="synthetic tool")
    options = dict(best=base, risk=dict(base, total_cost_minor=10, residual_risk=2),
                   cost=dict(base, total_cost_minor=2500, installation_difficulty=1),
                   thick=dict(base, head_max_mm=10), hard=dict(base, manufacturing_difficulty=3),
                   slow=dict(base, installation_difficulty=3), unknown=dict(base, safety="unknown"))
    data = dict(project="Test", revision="A", part_no="SL-09", material="SUS304", basis="trial", cost_basis="test",
                length_mm=24, stock_mm=20, bore_mm=10, window_mm=[6, 16], step_mm=.5, diameter_error_mm=.05,
                eccentricity_mm=.03, edge_error_mm=.1, clearance_mm=.5, slack_max_mm=.45,
                wall_min_mm=2.5, options=options)
    return SpannerSleeve(**dict(data, **changes))


def test_sleeve_from_tool_limits_and_unambiguous_priorities():
    result = plan_sleeve(request())
    assert result["selected"] == "best" and not result["production_release"]
    assert result["candidates"]["thick"]["issues"] == ["axial_window"]
    assert result["candidates"]["unknown"]["issues"] == ["safety"]
    j = result["job"]
    model = resolve_part(PartSpec(**j["part"]))
    plan = plan_part_drawing(DrawingSpec(**j["drawing"]), model)
    assert j["drawing"]["title_block"]["designer"] == "AI"
    assert "对边 16，距轴起端 7.25，长 7.5" in str(plan.notes)
    assert "原图" not in str(plan.notes) and "禁止投产" in str(plan.notes)
    assert result["candidates"]["best"]["minimum_wall_mm"] == pytest.approx(2.89)
    q = request()
    q.options["same"] = q.options["best"]
    assert "job" not in plan_sleeve(q)


def test_density_requires_an_explicit_basis_and_never_changes_the_geometry():
    from pydantic import ValidationError
    from cadmcp.materials import density

    with pytest.raises(ValidationError):
        request(density={"kg_m3": 7900})
    source = request(density={"kg_m3": 7900, "basis": "local trial only"})
    result = plan_sleeve(source)
    part = PartSpec(**result["job"]["part"])
    other = PartSpec(**plan_sleeve(request())["job"]["part"])
    assert part.material_density_kg_m3 == 7900 and other.material_density_kg_m3 is None
    assert part.properties["CADMCP_DensityBasis"] == source.density.basis
    assert resolve_part(part).volume_mm3 == resolve_part(other).volume_mm3
    assert density(part.material) == 7930 and not result["production_release"]


@pytest.mark.parametrize("changes, issue", [
    (dict(bore_mm=11), "remaining_wall"), (dict(diameter_error_mm=.1), "opening"),
    (dict(slack_max_mm=.34), "slack"), (dict(stock_mm=18), "chord"),
    (dict(window_mm=[6, 13.6]), "axial_window"),
])
def test_failed_tool_constraints_prevent_job(changes, issue):
    out = plan_sleeve(request(**changes))
    assert "job" not in out and issue in out["candidates"]["best"]["issues"]


def test_opposed_flats_mcp_separates_measurement_and_design(tmp_path, svc):
    pytest.importorskip("OCP")
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from cadmcp.learn.step_pair import _mounted

    ws = tmp_path/"ws"
    ws.mkdir(exist_ok=True)
    q = request()
    body = _solid(q, q.options["best"], plan_sleeve(q)["candidates"]["best"])

    def step(shape, name):
        f = ws/(name+".step")
        w = STEPControl_Writer()
        w.Transfer(shape, STEPControl_AsIs)
        w.Write(str(f))
        return dict(file=str(f), sha256=sha256(f.read_bytes()).hexdigest())

    original = step(body, "ok")
    shifted = step(_mounted(body, [[0, 0, -1, 13], [.6, .8, 0, 9], [.8, -.6, 0, -8]]), "wrong_pose")
    api = init(svc)

    async def check():
        route = await api.call_tool("cad_plan_workflow", dict(specs=[], activities=["spanner-sleeve"]))
        assert "cad_plan_spanner_sleeve" in route.structured_content["activities"]["suggested_tools"]
        probe = await api.call_tool("cad_inspect_spanner_flats", dict(source=shifted))
        assert probe.structured_content["flat_bands"]["longest_mm"] == pytest.approx(7.5, abs=3e-5)
        wrong = await api.call_tool("cad_inspect_fastener_step", dict(source=original))
        assert "error" in wrong.structured_content
        for ref, ok in ((original, True), (shifted, False)):
            args = dict(request=dict(q.model_dump(mode="json"), built=ref))
            result = (await api.call_tool("cad_plan_spanner_sleeve", args)).structured_content
            assert result["export_check"]["matched"] is ok
            assert ("job" in result) is ok
            assert not result["production_release"]
        (ws/"ok.step").write_bytes(b"edited")
        error = await api.call_tool("cad_inspect_spanner_flats", dict(source=original))
        assert "error" in error.structured_content

    anyio.run(check)
