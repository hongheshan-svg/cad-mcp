"""库条目核对状态、示例件拦截、长螺钉、螺钉头包络、审批署名和弱检索匹配。"""
import pytest

from cadmcp import calc, rules
from cadmcp.errors import SPEC_INVALID, CadError
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.library import Library
from cadmcp.registry import catalog, modules
from cadmcp.registry.model import Entry
from cadmcp.registry.search import score

PUSH = dict(stroke_mm=30, thrust_N=100, pressure_MPa=0.5, load_rate=0.5, install_height_mm=200,
            side_load_N=0, needs_guide=False, speed_mm_s=100)


def test_search_reports_status_and_puts_examples_last():
    rows = Library.default().search("缸径32")
    states = [r["status"] for r in rows]
    assert states == sorted(states, key=lambda s: s == "example") and "example" in states
    old = next(r for r in rows if r["code"] == "CYL-SC32x50")
    assert old["replaced_by"] == "CYL-ISO32x50" and "示例" in old["note"] and "示例气缸" in old["title"]
    assert Library.default().search("LGR-15")[0]["status"] == "未标注"
    assert Library.default().items["SRV-60-400W"]["status"] == "example"


@pytest.mark.parametrize("params,expected", [
    (dict(force_N=100, stroke_mm=30), ["CYL-ISO32x50"]),
    (dict(load_kg=12, orientation="vertical", stroke_mm=100), ["CYL-ISO32x100"]),
    (dict(force_N=300, stroke_mm=90), ["CYL-ISO40x100"]),
    (dict(force_N=300, stroke_mm=500), []),
])
def test_cylinder_matches_are_smallest_verified(params, expected):
    report = calc.run("cylinder", params)
    calc.add_library_matches(report, Library.default())
    assert report["library_matches"] == expected
    assert "SC" not in report["selection"]["model_hint"]


def test_saved_report_with_old_model_hint_still_verifies():
    report = calc.run("cylinder", dict(force_N=300, stroke_mm=50))
    report["selection"] = {**report["selection"], "model_hint": "SC40x50"}
    assert calc.verify_calculation(report, "cylinder")["selection"]["model_hint"] == "SC40x50"
    report["selection"]["model_hint"] = "SC63x50"
    with pytest.raises(ValueError):
        calc.verify_calculation(report, "cylinder")


def test_example_mount_warns():
    part = resolve_part(PartSpec.model_validate(dict(
        name="MP", part_no="MP-1", title="板", material="AL6061-T6", surface_treatment="无",
        base={"type": "extrude", "profile": {"shape": "rect", "width": 120, "height": 100}, "thickness": 12},
        features=[{"feature": "mount", "name": "Motor", "item": "SRV-60-400W"}])))
    found = [f for f in rules.check_part(part) if f["rule"] == "R020"]
    assert [(f["severity"], f["target"]) for f in found] == [("warning", "SRV-60-400W")]


def test_example_component_warns_in_assembly(svc):
    from cadmcp.ir import AssemblySpec

    svc.change_begin("E")
    result = svc.build(AssemblySpec.model_validate({
        "name": "A", "part_no": "A-1", "title": "组件",
        "components": [{"id": "cyl", "source": "lib:CYL-SC32x50"}]}))
    found = [f for f in result["rules"]["findings"] if f["rule"] == "A013"]
    assert [(f["severity"], f["target"]) for f in found] == [("warning", "CYL-SC32x50")]


@pytest.mark.parametrize("source", ["lib:CYL-SC32x50", "lib:SRV-60-400W"])
def test_project_geometry_rejects_example_parts(source):
    assembly = {"name": "A", "part_no": "A-1", "title": "组件", "components": [{"id": "c", "source": source}]}
    with pytest.raises(CadError) as error:
        modules.assembly_geometry(Library.default(), [], assembly)
    assert error.value.code == SPEC_INVALID and "示例件" in error.value.message


def test_expand_rejects_item_marked_example():
    items = [dict(i) for i in Library.default().items.values()]
    next(i for i in items if i["code"] == "PRF-4040")["status"] = "example"
    with pytest.raises(CadError, match="示例件 PRF-4040|PRF-4040（"):
        modules.expand("pneumatic-push", PUSH, prefix="X", library=Library(items))


def test_long_socket_head_screws():
    library = Library.default()
    for size, lengths in {5: (8, 50), 6: (10, 60), 8: (12, 80), 10: (16, 100), 12: (20, 120)}.items():
        found = sorted(int(c.split("x")[1]) for c in library.items if c.startswith(f"SHCS-M{size}x"))
        assert (found[0], found[-1]) == lengths
    screw = modules.screw_from_library(library, size="M8", grip_mm=21.4, min_engagement_d=1, max_engagement_mm=20)
    assert screw == {"code": "SHCS-M8x30", "length": 30, "engagement": 8.6, "dia": 8.0}
    assert library.get("SHCS-M8x80").threads == [(-80.0, -52.0, 8.0)]


def test_push_plate_keeps_half_diameter_under_screw_head():
    out = modules.expand("pneumatic-push", PUSH, prefix="X")
    assert out["derived"]["plate_T"] - 9 >= 4
    motion = out["motions"]["rod"]
    assert motion["states"] == {"retracted": 0, "required": pytest.approx(0.6), "extended": 1}
    assert out["derived"]["overtravel"] == 20
    assert any("限位" in line for line in out["acceptance"])


def test_screw_heads_and_nut_are_leaves():
    leaves = {x["path"]: x for x in modules.expand("pneumatic-push", PUSH, prefix="X")["leaves"]}
    assert leaves["plate/Post[1]"]["bbox"] == [-71.5, -58.5, -6.5, 6.5, 6.0, 14.0]
    assert leaves["base/Post[1]"]["bbox"][4:] == [1.0, 9.0]
    assert leaves["plate/Cyl_Screw[1]"]["bbox"] == [11.25, 21.25, 11.25, 21.25, 15, 21]  # 板上面露头
    assert sum("Cyl_Screw" in p for p in leaves) == 4
    support = modules.expand("four-post-support", dict(
        passage_width_mm=80, passage_height_mm=60, plate_length_mm=180, plate_width_mm=120, load_N=500,
        safety_factor=2, max_deflection_mm=0.1, screw="M8", load_is_static=True, lateral_load_N=0), prefix="S")
    assert sum("PostHole" in x["path"] for x in support["leaves"]) == 8
    head = modules.expand("rod-pusher", dict(cylinder="CYL-ISO32x50", load_is_centered=True, load_is_static=True),
                          prefix="H")
    nut = next(x for x in head["leaves"] if x["path"] == "head/RodThread[1]")
    assert nut["bbox"] == [-9.815, 9.815, -9.815, 9.815, -5, 0]


def _entry(**kw):
    return Entry(id="card/x", title="x", summary="x", source="x", status="approved", **kw)


@pytest.mark.parametrize("name", ["AI", " ", "ai", "Claude", "claude-opus-5", "Claude Sonnet 4.5", "GPT-5", "模型",
                                  "AI助手", "Anthropic Claude"])
def test_machine_or_blank_approver_rejected(name):
    with pytest.raises(ValueError):
        _entry(approved_by=name)


@pytest.mark.parametrize("name", ["张工", "Ai Wei", "Claude Monet", "Kim Li"])
def test_person_approver_accepted(name):
    assert _entry(approved_by=name).approved_by == name


def test_single_generic_word_is_not_a_match():
    entry = catalog.catalog().get("module/four-post-support")
    assert score("转角支架", entry) == 0
    assert score("支架", entry) and score("四柱支架", entry)


def test_learned_items_rank_above_examples():
    from types import SimpleNamespace

    from cadmcp.gateway.service import CadService

    learned = SimpleNamespace(library_items=lambda query, category, include_archive=False: [{"code": "LEARNED-CYL"}])
    service = SimpleNamespace(library=Library.default(), learned=learned)
    items = CadService.search_library(service, "CYL")["items"]
    codes = [row["code"] for row in items]
    examples = [i for i, row in enumerate(items) if row.get("status") == "example"]
    assert examples and codes.index("LEARNED-CYL") < examples[0] and examples[-1] == len(items) - 1
