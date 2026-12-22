"""明细表续排（GB/T 10609.2）：标题栏上方放不下时紧靠标题栏左边自下而上续排；再放不下按 A4 续页由上而下单独给出。"""
import tempfile

import pytest

from cadmcp.adapters.mock import MockAdapter
from cadmcp.detailing import (BOM_PAGE_ROWS, _leaders_cross, bom_capacity_above, bom_left_box, bom_segments,
                              plan_assembly_drawing)
from cadmcp.errors import CAPABILITY_UNSUPPORTED, CadError
from cadmcp.gateway.service import CadService
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.leader_clearance import leader_targets
from cadmcp.render_svg import render, render_bom_pages


def _big(kinds: int, screws: int = 4):
    """底板 + screws 个螺钉 + kinds 种垫块（明细表 kinds + 2 行）。"""
    svc = CadService.from_config(None, None, tempfile.mkdtemp())
    svc.change_begin("BIG")
    pos = [[-30 + 20 * (i % 4), -30 + 20 * (i // 4)] for i in range(screws)]
    svc.build(PartSpec.model_validate({
        "name": "BASE", "part_no": "B-1", "title": "底板", "material": "Q235",
        "base": {"type": "extrude", "profile": {"shape": "rect", "width": 100, "height": 100}, "thickness": 20},
        "features": [{"feature": "hole", "name": "M6", "type": "tapped", "size": "M6", "depth": 12, "positions": pos}]}))
    comps = [{"id": "base", "source": "part:BASE"}]
    for k in range(kinds):
        svc.build(PartSpec.model_validate({
            "name": f"BLK{k}", "part_no": f"K-{k}", "title": f"垫块{k}", "material": "45#",
            "base": {"type": "extrude", "profile": {"shape": "rect", "width": 10 + k % 7, "height": 10}, "thickness": 5}}))
        comps.append({"id": f"blk{k}", "source": f"part:BLK{k}", "place": {"offset": [-45, -45, 20 + 5 * k]}})
    comps += [{"id": f"s{i}", "source": "lib:SHCS-M6x20", "place": {"offset": [p[0], p[1], 20]}} for i, p in enumerate(pos)]
    svc.build(AssemblySpec.model_validate({"name": "TOP", "part_no": "T-1", "title": "总装", "components": comps}))
    return svc, svc._models()["TOP"].resolved


def test_small_bom_stays_above_title_block():
    _, a = _big(3)
    plan = plan_assembly_drawing(DrawingSpec(model="TOP"), a)
    assert plan.bom_layout == "above" and len(plan.bom) <= bom_capacity_above(plan)
    assert [g["page"] for g in bom_segments(plan)] == [0]
    assert "sheets" not in plan.title_block


def test_long_bom_goes_to_a4_continuation_pages():
    _, a = _big(40)
    plan = plan_assembly_drawing(DrawingSpec(model="TOP", sheet="A3"), a)
    n = len(plan.bom)
    assert n > bom_capacity_above(plan) and plan.bom_layout == "pages"
    segs = bom_segments(plan)
    assert [g["page"] for g in segs] == [1, 2] and all(g["header"] == "top" for g in segs)
    assert [r["item"] for g in segs for r in g["rows"]] == list(range(1, n + 1))  # 由上而下、连续编号
    assert len(segs[0]["rows"]) == BOM_PAGE_ROWS and segs[1]["blank"] == BOM_PAGE_ROWS - (n - BOM_PAGE_ROWS)
    assert plan.title_block["sheets"] == "共 3 张 第 1 张"
    _, out = render(plan, a)
    assert out["bom_pages"] == 2 and len(out["bom_rows"]) == n
    assert not any(str(x).startswith("第") for k in ("collisions", "crossings", "outside") for x in out[k])
    pages = render_bom_pages(plan)
    assert len(pages) == 2 and "共 3 张 第 2 张" in pages[0][0] and "张次" in pages[0][0]
    for _, po in pages:  # 续页：表格与标题栏都在图框内，不压字
        assert not po["collisions"] and not po["crossings"] and not po["outside"]


def test_bom_continues_left_of_title_block_when_views_leave_room():
    _, a = _big(60)
    plan = plan_assembly_drawing(DrawingSpec(model="TOP", sheet="A2"), a)
    assert plan.bom_layout == "left" and 0 < plan.bom_split < len(plan.bom)
    above, left = bom_segments(plan)
    assert above["header"] == left["header"] == "bottom"  # 同样自下而上
    assert [r["item"] for r in above["rows"] + left["rows"]] == list(range(1, len(plan.bom) + 1))
    lb = bom_left_box(plan)
    W, H = plan.sheet_size
    assert lb[2] == W - 5 - 180 and lb[1] == 5 and lb[3] <= H - 7  # 紧靠标题栏左边、贴下图框
    for v in plan.views:  # 不压视图
        cx, cy = v.origin_on_sheet
        w, h = v.size_mm
        assert cx + w / 2 < lb[0] or cy - h / 2 > lb[3]
    _, out = render(plan, a)
    assert len(out["bom_rows"]) == len(plan.bom)


def test_mock_writes_continuation_previews_and_native_targets_refuse(monkeypatch):
    svc, _ = _big(40)
    r = svc.build(DrawingSpec.model_validate({"kind": "drawing", "name": "TOP_DRW", "model": "TOP", "sheet": "A3"}))
    assert r["bom_layout"] == "pages" and len(r["preview_pages"]) == 2
    assert all(p.endswith((f"_{k}.svg")) for p, k in zip(r["preview_pages"], (2, 3)))
    monkeypatch.setattr(MockAdapter, "supports_bom_continuation", False)
    with pytest.raises(CadError) as e:
        svc.build(DrawingSpec.model_validate({"kind": "drawing", "name": "TOP_DRW2", "model": "TOP", "sheet": "A3"}))
    assert e.value.code == CAPABILITY_UNSUPPORTED and "续" in e.value.message


# ---- 序号排布（GB/T 4458.2）：大装配选分得最开的视图，一边排不下时四周槽位整体分配（CP-SAT） ----

def _fixture(kinds: int):
    """夹具底板 + kinds 种支座（各 2 个螺钉），成行成列排在底板上：主视图里前后遮挡，俯视图里各自分开。"""
    import math
    svc = CadService.from_config(None, None, tempfile.mkdtemp())
    svc.change_begin("FIX")
    side = math.ceil(math.sqrt(kinds))
    L = side * 60 + 40
    cells = [(-L / 2 + 50 + 60 * (i % side), -L / 2 + 50 + 60 * (i // side)) for i in range(kinds)]
    svc.build(PartSpec.model_validate({
        "name": "BASE", "part_no": "JJ-00", "title": "夹具底板", "material": "Q235",
        "base": {"type": "extrude", "profile": {"shape": "rect", "width": L, "height": L}, "thickness": 25},
        "features": [{"feature": "hole", "name": "M6", "type": "tapped", "size": "M6", "depth": 12,
                      "positions": [[x + dx, y] for x, y in cells for dx in (-15, 15)]}]}))
    comps = [{"id": "base", "source": "part:BASE"}]
    for k, (x, y) in enumerate(cells):
        h = 15 + (k * 7) % 40
        svc.build(PartSpec.model_validate({
            "name": f"BLK{k}", "part_no": f"JJ-{k + 1:02d}", "title": f"支座{k + 1}", "material": "45#",
            "base": {"type": "extrude", "profile": {"shape": "rect", "width": 44, "height": 24 + k % 3 * 4}, "thickness": h},
            "features": [{"feature": "hole", "name": "C", "type": "counterbore", "size": "M6", "positions": [[-15, 0], [15, 0]]}]}))
        comps.append({"id": f"blk{k}", "source": f"part:BLK{k}", "place": {"offset": [x, y, 25]}})
        comps += [{"id": f"s{k}_{j}", "source": "lib:SHCS-M6x20", "place": {"offset": [x + dx, y, 25 + h]}}
                  for j, dx in enumerate((-15, 15))]
    svc.build(AssemblySpec.model_validate({"name": "TOP", "part_no": "JJ-0", "title": "夹具", "components": comps}))
    return svc, svc._models()["TOP"].resolved


def _leaders_ok(plan):
    from cadmcp.detailing import BALLOON_R, _leaders_cross, _seg_point_dist
    W, H = plan.sheet_size
    bs = plan.balloons
    for i, b in enumerate(bs):
        x, y = b["pos"]
        assert 5 + BALLOON_R < x < W - 5 - BALLOON_R and 5 + BALLOON_R < y < H - 5 - BALLOON_R
        for o in bs[:i]:
            assert not _leaders_cross(b["anchor"], b["pos"], o["anchor"], o["pos"]), (b["item"], o["item"])
            assert _seg_point_dist(o["pos"], b["anchor"], b["pos"]) > BALLOON_R, (b["item"], o["item"])
            assert _seg_point_dist(b["pos"], o["anchor"], o["pos"]) > BALLOON_R, (b["item"], o["item"])


@pytest.mark.parametrize("time_limit", [None, 1.0, 0.1])  # 首次求解限时更短：模拟别的平台停在较差的可行解
def test_crowded_fixture_balloons_go_on_plan_view_without_crossings(monkeypatch, time_limit):
    if time_limit is not None:
        from cadmcp.detailing import balloons as detailing  # 补丁要打在调用方所在的子模块

        solve = detailing._solve_balloon_slots
        monkeypatch.setattr(detailing, "_solve_balloon_slots", lambda *a, **k: solve(*a, **({**k, "time_limit": time_limit} if not k else k)))
    _, a = _fixture(36)
    plan = plan_assembly_drawing(DrawingSpec(model="TOP"), a)
    assert plan.sheet == "A3" and plan.balloon_view == "top"  # 主视图前后遮挡：改标俯视图，A3 排得开
    assert [b["item"] for b in plan.balloons] == list(range(1, len(plan.bom) + 1))
    # 俯视图左侧是竖直总体尺寸线（4599466c 起引线不得穿过它），左列只剩尺寸线两端之外的槽位，不再要求用到左边
    assert {b["side"] for b in plan.balloons} >= {"top", "right", "bottom"}
    overall = [t for t in leader_targets(plan) if t["kind"] == "overall"]
    assert {t["ref"] for t in overall} >= {"overall_x", "overall_y"}
    assert not [(t["ref"], b["item"]) for t in overall for b in plan.balloons
                if _leaders_cross(*t["ends"], b["anchor"], b["pos"])]
    assert not any(b.get("overflow") for b in plan.balloons)
    assert not [f for f in plan.extra_findings if f["rule"] == "D025"]
    _leaders_ok(plan)
    _, out = render(plan, a)
    assert not out["crossings"] and not out["collisions"] and not out["outside"]
    assert sorted(out["balloon_items"]) == list(range(1, len(plan.bom) + 1))


def test_small_assembly_keeps_balloons_on_main_view():
    _, a = _big(3)
    plan = plan_assembly_drawing(DrawingSpec(model="TOP"), a)
    assert plan.balloon_view == "" and plan.balloons


def test_native_targets_get_balloons_on_main_view(monkeypatch):
    svc, _ = _fixture(12)
    monkeypatch.setattr(MockAdapter, "supports_bom_continuation", False)
    monkeypatch.setattr(MockAdapter, "supports_balloon_view", False)
    svc.build(DrawingSpec.model_validate({"kind": "drawing", "name": "FIX_DRW", "model": "TOP", "sheet": "A2"}))
    assert svc._models()["FIX_DRW"].resolved.balloon_view == ""
    monkeypatch.setattr(MockAdapter, "supports_balloon_view", True)
    svc.build(DrawingSpec.model_validate({"kind": "drawing", "name": "FIX_DRW2", "model": "TOP", "sheet": "A2"}))
    assert svc._models()["FIX_DRW2"].resolved.balloon_view == "top"


def test_unplaceable_balloons_are_reported(monkeypatch):
    import cadmcp.detailing.balloons as D
    _, a = _fixture(36)
    monkeypatch.setattr(D, "_solve_balloon_slots", lambda *args, **kw: None)
    plan = plan_assembly_drawing(DrawingSpec(model="TOP"), a)
    finding = next(f for f in plan.extra_findings if f["rule"] == "D025")
    assert "子装配" in finding["fix"]


# ---- 子装配：总装图按零件画出子装配，明细表只占一行、只引一个序号 ----

def _with_subassemblies():
    svc = CadService.from_config(None, None, tempfile.mkdtemp())
    svc.change_begin("SUB")
    svc.build(PartSpec.model_validate({
        "name": "SEAT", "part_no": "ZC-01", "title": "轴承座", "material": "HT200",
        "base": {"type": "extrude", "profile": {"shape": "rect", "width": 120, "height": 100}, "thickness": 20},
        "features": [{"feature": "hole", "name": "Seat", "type": "simple", "size": 47, "tolerance": "H7", "positions": [[0, 0]]}]}))
    svc.build(PartSpec.model_validate({
        "name": "SH", "part_no": "ZC-02", "title": "轴", "material": "45#",
        "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 50, "diameter": 20, "tolerance": "k6"},
                                                         {"length": 10, "diameter": 27}]}}))
    svc.build(AssemblySpec.model_validate({"name": "BRGU", "part_no": "ZC-00", "title": "轴承座组件", "components": [
        {"id": "shaft", "source": "part:SH"}, {"id": "brg", "source": "lib:BRG-6204", "place": {"offset": [0, 0, 5]}},
        {"id": "seat", "source": "part:SEAT", "place": {"offset": [0, 0, 5]}}]}))
    svc.build(PartSpec.model_validate({
        "name": "BP", "part_no": "ZJ-01", "title": "底板", "material": "Q235",
        "base": {"type": "extrude", "profile": {"shape": "rect", "width": 400, "height": 160}, "thickness": 20}}))
    svc.build(AssemblySpec.model_validate({"name": "TOPA", "part_no": "ZJ-00", "title": "传动装置", "components": [
        {"id": "base", "source": "part:BP"},
        {"id": "u1", "source": "asm:BRGU", "place": {"offset": [-110, 0, 20]}},
        {"id": "u2", "source": "asm:BRGU", "place": {"offset": [110, 0, 20]}}]}))
    return svc, svc._models()["TOPA"].resolved


def test_subassembly_flattens_for_drawing_with_composed_transforms():
    _, a = _with_subassemblies()
    flat = a.flattened()
    assert [i.id for i in a.instances] == ["base", "u1", "u2"]
    assert sorted(i.id for i in flat.instances) == sorted(["base"] + [f"{u}/{c}" for u in ("u1", "u2") for c in ("shaft", "brg", "seat")])
    seat2 = next(i for i in flat.instances if i.id == "u2/seat").world_bbox
    assert (seat2.xmin + seat2.xmax) / 2 == pytest.approx(110) and seat2.zmin == pytest.approx(25)  # 20 + 5


def test_general_assembly_draws_subassembly_parts_but_one_bom_row_and_balloon():
    _, a = _with_subassemblies()
    plan = plan_assembly_drawing(DrawingSpec(model="TOPA"), a)
    rows = {r["part_no"]: r for r in plan.bom}
    assert set(rows) == {"ZJ-01", "ZC-00"} and rows["ZC-00"]["qty"] == 2 and rows["ZC-00"]["kind"] == "assembly"
    assert sorted(b["part_no"] for b in plan.balloons) == ["ZC-00", "ZJ-01"]
    sub = next(b for b in plan.balloons if b["part_no"] == "ZC-00")
    assert sub["instance"] in ("u1", "u2")
    assert not plan.asm_section and not plan.asm_section_flat  # 顶层无回转件不剖（与 CAD 端按顶层组件规划一致）
    assert len(plan.axes) > 2  # 子装配里的轴、轴承有轴线
    assert plan.bom_layout == "above"
    svg, out = render(plan, a)
    assert not out["crossings"] and not out["collisions"] and not out["outside"]
    assert svg.count("<circle") > 6  # 轴承座孔、轴承等按零件画出（不是一个包络方块）


def test_preview_section_classifies_parts_inside_subassemblies():
    svc, _ = _with_subassemblies()
    svc.build(AssemblySpec.model_validate({"name": "TOPB", "part_no": "ZJ-10", "title": "传动装置2", "components": [
        {"id": "base", "source": "part:BP"}, {"id": "axle", "source": "part:SH", "place": {"offset": [0, 0, 20]}},
        {"id": "u1", "source": "asm:BRGU", "place": {"offset": [-110, 0, 20]}}]}))
    a = svc._models()["TOPB"].resolved
    plan = plan_assembly_drawing(DrawingSpec(model="TOPB"), a)
    assert set(plan.asm_section["hatch"]) == {"base", "u1"}  # CAD 端：按顶层组件（子装配整体剖切）
    flat = plan.asm_section_flat  # 预览：子装配里的轴不剖、轴承规定画法、座有剖面线
    assert set(flat["exclude"]) == {"axle", "u1/shaft"} and flat["bearings"] == ["u1/brg"] and "u1/seat" in flat["hatch"]
    _, out = render(plan, a)
    assert not out["crossings"] and not out["collisions"] and not out["outside"]


# ---- 大装配：结构树分页、返回精简、后台任务 ----

def test_structure_tree_pages_filters_and_descends_into_subassemblies():
    svc, _ = _with_subassemblies()
    r = svc.get_structure("TOPA")
    assert [n["path"] for n in r["nodes"]] == ["base", "u1", "u2"] and r["next_offset"] is None
    assert r["summary"]["parts_total"] == 7 and r["summary"]["subassemblies"] == 2
    assert r["summary"]["by_kind"]["standard"] == 2  # 两个子装配里各一个轴承（标准件）
    deep = svc.get_structure("TOPA", depth=2, limit=4)
    assert deep["total"] == 9 and deep["next_offset"] == 4 and [n["level"] for n in deep["nodes"]] == [0, 0, 1, 1]
    rest = svc.get_structure("TOPA", depth=2, offset=4, limit=4)
    assert rest["offset"] == 4 and len(rest["nodes"]) == 4 and rest["next_offset"] == 8
    inside = svc.get_structure("TOPA", path="u2")
    assert [n["path"] for n in inside["nodes"]] == ["u2/shaft", "u2/brg", "u2/seat"]
    assert [n["path"] for n in svc.get_structure("TOPA", depth=3, query="轴承座")["nodes"]] == ["u1", "u1/seat", "u2", "u2/seat"]
    assert {n["path"] for n in svc.get_structure("TOPA", depth=3, kind="standard")["nodes"]} == {"u1/brg", "u2/brg"}
    import json
    from pathlib import Path
    assert len(json.loads(Path(r["full_tree_file"]).read_text(encoding="utf-8"))) == 9
    with pytest.raises(CadError):
        svc.get_structure("TOPA", path="base")


def test_large_assembly_results_are_compacted_with_full_file():
    import json
    from pathlib import Path
    svc, _ = _fixture(70)  # 1 + 70 + 140 = 211 个实例
    r = svc.get_model("TOP")
    assert r["compacted"]["instances"] == 211
    screws = next(row for row in r["bom"] if row["kind"] == "standard")
    assert len(screws["instances"]) == 5 and screws["instances_total"] == 140
    full = json.loads(Path(r["compacted"]["full_result_file"]).read_text(encoding="utf-8"))
    assert len(next(row for row in full["bom"] if row["kind"] == "standard")["instances"]) == 140
    small, _ = _big(3)
    assert "compacted" not in small.get_model("TOP")


def test_background_job_runs_tool_and_blocks_other_calls():
    import anyio
    from cadmcp.gateway import server as srv
    svc, _ = _big(3)
    server = srv.init(svc)
    srv._jobs = type(srv._jobs)()

    async def run():
        sub = await server.call_tool("cad_build_drawing", {"spec": {"kind": "drawing", "name": "TOP_DRW", "model": "TOP"},
                                                           "background": True})
        job = sub.structured_content
        assert job["ok"] and job["job_id"].startswith("j-") and job["status"] in ("queued", "running")
        done = srv._jobs.wait(job["job_id"])
        assert done["status"] == "done" and done["result"]["ok"] and done["result"]["name"] == "TOP_DRW"
        listed = (await server.call_tool("cad_job_status", {})).structured_content
        assert [j["job_id"] for j in listed["jobs"]] == [job["job_id"]]

    anyio.run(run)
    gate = __import__("threading").Event()
    slow = srv._jobs.submit("slow", {}, lambda: (gate.wait(5), {"ok": True})[1])

    async def busy():
        r = (await server.call_tool("cad_get_model", {"name": "TOP"})).structured_content
        assert r["error"]["code"] == "TARGET_BUSY" and "cad_job_status" in r["error"]["hint"]
        st = (await server.call_tool("cad_job_status", {})).structured_content  # 任务运行时仍可查询
        assert st["ok"]
    anyio.run(busy)
    gate.set()
    assert srv._jobs.wait(slow["job_id"])["status"] == "done"
