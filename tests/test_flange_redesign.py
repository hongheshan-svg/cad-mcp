from copy import deepcopy
from hashlib import sha256
from pathlib import Path

import anyio
import pytest
from pydantic import ValidationError

from cadmcp.detailing import plan_shaft_drawing
from cadmcp.catalogs.fastener import CatalogRequest, FlangeSource, read_record
from cadmcp.gateway.server import init
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from test_fastener_catalog import example, run, source
from test_through_preload import process, state
import retired_entries as retired


def redesign(tmp_path):
    q = example(tmp_path)
    q["loading"] = dict(basis="test", residual_min_N=300, ring_pressure_MPa=40, plate_pressure_MPa=32,
                        states=[state("pull", [31.5, 0, 8], [0, 0, 400]),
                                state("slide", [0, 0, 8], [320, 0, 160], 5040)])
    for option in q["options"].values():
        option["preload"] = process()
    common = ("Thread Size\nM5 (5 mm)\nThread Pitch\n0.8 mm\nMaterial\nTest\nDrive Size (J)\n"
              "10 mm Tolerance: +0/-0.22 mm\nFlange Diameter (D)\n14.2 mm\nManufacturing Standard\n")
    bolt = common+"DIN 6921\nLength (L)\n25 mm Tolerance: +0.42/-0.42 mm\nHead Height (H)\n6.6 mm\n" \
                  "Fully Threaded\nYes\nFlange Length (FL)\n1.1 mm"
    nut = common+"DIN 6923\nThickness (L)\n6 mm Tolerance: +0/-0.3 mm\nFlange Thickness (FL)\n1.1 mm"

    def alternative(code, text, head=False):
        record = source(tmp_path/(code+".txt"), code, text, 5, 200)
        return dict(record, basis="trial", safety="pass", residual_risk=2, flange_error_mm=.2,
                    head_error_mm=.2 if head else None, manufacturing_difficulty=2, installation_difficulty=1,
                    additional_cost_minor=10, seat=dict(bearing_min_mm=12.5, relief_max_mm=6,
                                                        extra_axial_mm=10, tool_diameter_mm=17))

    q["redesign"] = dict(base="normal", applicability="test",
                         alternatives=dict(b2=alternative("B2", bolt, True), n2=alternative("N2", nut)))
    return q


def test_reconstructs_after_failure_without_changing_working_conditions(tmp_path):
    q = redesign(tmp_path)
    original = deepcopy(q)
    result = run(q)
    assert q == original
    assert result["selected"] == "F3" and result["pair"]["selected"] == "9"
    assert result["loading"]["inputs"]["states"][0]["design_factor"] == 1.25
    assert not any(result[k] for k in ("purchase_authorized", "thread_verified", "load_verified", "production_release"))
    prior = result["redesign"]["initial"]
    assert all(row["issues"] for row in prior.values())
    assert "plate_bearing" in prior["C4"]["issues"] and "thread_rating_not_applicable" in prior["C4"]["issues"]
    trials = result["search"]["combinations"]
    assert len(trials) == 9 and all(c["issues"] for k, c in trials.items() if k != "C6")
    assert trials["C3"]["issues"] == ["ring_stroke"] and trials["C9"]["issues"] == ["short"]
    win = result["candidates"]["F3"]
    assert win["projection_mm"] == pytest.approx([1.08, 2.92])
    assert win["length_error_mm"] == .42 and win["head"]["height_error_mm"] == .2
    assert win["head"]["extra_axial_mm"] == 12
    assert win["window"]["overlap_min_mm"] == pytest.approx(4.9)
    assert win["requirements"]["nut_height_min_mm"] == pytest.approx(4.8)
    assert win["requirements"]["bearing_min_mm"]["head"] > 10
    assert win["requirements"]["peak_N"] == 1615
    assert win["window"]["required_min_N"] == pytest.approx(880)
    assert win["window"]["allowed_max_N"] == pytest.approx(1635)
    assert win["combined"]["residual_risk"] == 2
    assert win["combined"]["total_cost"] == 740
    jobs = result["trial"]["jobs"]
    assert jobs[2]["part"]["parameters"]["OD"] == jobs[3]["part"]["parameters"]["OD"] == 14.4
    assert "法兰替换" in str(result["trial"]["assembly_drawing"])


def test_flanged_shoulder_keeps_diameter_clear_of_outline():
    p = resolve_part(PartSpec(name="Gauge", title="Gauge", part_no="G1", material="AL6061",
                              base=dict(type="shaft", steps=[
                                  dict(length=6.6, diameter=14.4), dict(length=25, diameter=6.1)])))
    spec = DrawingSpec(model="Gauge", sheet="A3")
    assert plan_shaft_drawing(spec, p).scale == 5
    assert plan_shaft_drawing(spec.model_copy(update={"scale": 2.0}), p).scale == 2


def test_no_rescue_by_exaggerating_contact_or_discarding_unknowns(tmp_path):
    q = redesign(tmp_path)
    q["pair"]["options"] = {"9": q["pair"]["options"]["9"]}
    ref = q["redesign"]["alternatives"]["b2"]
    ref["seat"]["bearing_min_mm"] = 9.6
    rejected = run(q)
    assert "plate_bearing" in rejected["candidates"]["F3"]["issues"] and "trial" not in rejected
    ref["seat"]["bearing_min_mm"] = 14.1
    assert run(q)["candidates"]["F3"]["issues"] == ["catalog_head_land"]
    ref["seat"]["bearing_min_mm"] = 12.5
    ref["safety"] = "unknown"
    assert "safety_unknown" in run(q)["candidates"]["F3"]["issues"]
    ref["safety"] = "pass"
    ref["pack"] = None
    assert run(q)["issues"] == ["incomplete_comparison"]


def test_preserve_existing_solution_and_ignore_nonmatching_parts(tmp_path):
    q = redesign(tmp_path)
    q["pair"]["options"] = {"9": q["pair"]["options"]["9"]}
    for option in q["options"].values():
        option["preload"]["required_overlap_mm"] = 3.5
    q["loading"].update(plate_pressure_MPa=100, ring_pressure_MPa=100)
    result = run(q)
    assert result["selected"] == "normal" and "redesign" not in result
    q["loading"].update(plate_pressure_MPa=32, ring_pressure_MPa=40)
    for item in q["redesign"]["alternatives"].values():
        path = Path(item["file"])
        path.write_text(path.read_text(encoding="utf-8").replace("0.8 mm", "0.5 mm"), encoding="utf-8")
        item["sha256"] = sha256(path.read_bytes()).hexdigest()
    mismatch = run(q)
    assert "trial" not in mismatch and mismatch["redesign"]["excluded"] == {"b2": ["pitch_mm"], "n2": ["pitch_mm"]}


def test_redesign_requires_traceable_and_bounded_inputs(tmp_path):
    q = redesign(tmp_path)
    ref = q["redesign"]["alternatives"]["b2"]
    doc = Path(ref["file"]).read_text(encoding="utf-8")
    for invalid in (doc.replace("14.2 mm", "10 mm"), doc.replace("25 mm Tolerance: +0.42/-0.42 mm", "25 mm"),
                    doc.replace("Yes", "No"), doc.replace("1.1 mm", "7 mm")):
        with pytest.raises(ValueError):
            read_record(FlangeSource(**ref), invalid.encode())
    with pytest.raises(ValueError):
        read_record(FlangeSource(**dict(ref, head_error_mm=None)), doc.encode())
    q["redesign"]["base"] = "missing"
    with pytest.raises(ValidationError):
        CatalogRequest(**q)


def test_mcp_checks_redesign_source_before_using_it(tmp_path, svc):
    folder = tmp_path/"ws"
    folder.mkdir(exist_ok=True)
    q = redesign(folder)
    api = retired.init(svc)

    async def check():
        route = await api.call_tool("cad_plan_workflow", dict(specs=[], activities=["through-fastening"]))
        skill = await api.call_tool("cad_get_workflow", dict(topics=route.structured_content["topics"]))
        assert "flange_error_mm" in str(skill.structured_content["references"])
        result = await api.call_tool("cad_plan_catalog_fastening", dict(request=q))
        assert result.structured_content["selected"] == "F3"
        (folder/"B2.txt").write_bytes(b"changed")
        err = await api.call_tool("cad_plan_catalog_fastening", dict(request=q))
        assert "error" in err.structured_content and "trial" not in err.structured_content

    anyio.run(check)
