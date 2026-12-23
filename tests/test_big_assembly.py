"""大装配：件多时批量计算序号排布，结果必须与逐个计算相同；标准件库只解析一次。"""
import random

import numpy as np

from cadmcp.detailing import balloons
from cadmcp.library import Library


def test_bulk_counts_equal_one_by_one():
    r = random.Random(5)

    def at():
        return r.choice([r.uniform(0, 100), r.randint(0, 10) * 10.0])  # 整数格点：专门碰相切和共线
    for _ in range(3000):
        boxes = []
        for _ in range(r.randint(1, 12)):
            (x0, x1), (y0, y1) = sorted((at(), at())), sorted((at(), at()))
            boxes.append((x0, y0, x1, y1))
        start = at(), at()
        end = (start[0], at()) if r.random() < .3 else (at(), at())
        assert balloons._count_entered(start, end, boxes) == balloons._count_entered(start, end, np.array(boxes))
        assert balloons._count_covering(start, boxes) == balloons._count_covering(start, np.array(boxes))


def test_bulk_layout_matches_the_small_assembly_path(tmp_path, monkeypatch):
    from cadmcp.detailing import plan_assembly_drawing
    from cadmcp.gateway.service import CadService
    from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec

    svc = CadService.from_config(None, workspace_root=str(tmp_path))
    svc.change_begin("big")
    for k in range(8):
        svc.build(PartSpec.model_validate(dict(kind="part", name=f"P{k}", part_no=f"P-{k}", title=f"块{k}", material="Q235", base=dict(
            type="extrude", profile=dict(shape="rect", width=20 + k, height=20), thickness=10 + k))))
    svc.build(AssemblySpec.model_validate(dict(kind="assembly", name="Big", part_no="Big", title="大装配", components=[
        dict(id=f"c{i}", source=f"part:P{i % 8}", place=dict(offset=[i % 10 * 30, i // 10 * 30, 0])) for i in range(80)])))
    model = svc._models()["Big"].resolved
    seen = []
    for limit in (10, 10**6):
        monkeypatch.setattr(balloons, "BULK", limit)
        seen.append(plan_assembly_drawing(DrawingSpec(model="Big"), model).balloons)
    assert seen[0] == seen[1] and len(seen[0]) == 8


def test_library_copies_do_not_share_changes():
    one = Library.default()
    code = next(iter(one.items))
    one.items[code]["title"] = "改过"
    assert Library.default().items[code]["title"] != "改过"


def test_one_real_clash_is_not_buried_by_screw_overlaps(tmp_path):
    from cadmcp.gateway.service import _compact

    findings = [dict(rule="A001", severity="warning", target=f"base~s{i}", message="包围盒重叠 [10, 10, 5] mm") for i in range(1300)]
    findings.append(dict(rule="A001", severity="warning", target="b0~clash", message="包围盒重叠 [44, 24, 10] mm"))
    findings.append(dict(rule="A007", severity="error", target="x~y", message="回转件干涉"))
    out = _compact({"rules": {"findings": findings}}, tmp_path / "full.json", 2000)["rules"]
    assert [f["target"] for f in out["findings"]] == ["x~y", "b0~clash", "base~s0"]
    assert out["findings_total"] == 1302 and out["findings"][-1]["same_total"] == 1300


def test_too_many_kinds_stop_early_and_ask_for_subassemblies():
    from types import SimpleNamespace as NS

    import pytest

    from cadmcp.detailing import plan_assembly_drawing
    from cadmcp.errors import CadError
    from cadmcp.ir import DrawingSpec

    many = NS(name="Top", bom=lambda: [{"instances": [f"c{i}"]} for i in range(151)])
    with pytest.raises(CadError, match="151 种零件") as failed:
        plan_assembly_drawing(DrawingSpec(model="Top"), many)
    assert "子装配" in failed.value.hint


def test_balloons_off_the_frame_or_overlapping_are_errors():
    from types import SimpleNamespace as NS

    from cadmcp.detailing.assembly import _balloons_unreadable

    def sheet(*at):
        return _balloons_unreadable(NS(sheet_size=(420, 297), frame_left_mm=5.0, balloons=[{"pos": p} for p in at]))
    assert not sheet((50, 50), (60, 50), (411, 288))
    assert sheet((50, 50), (55, 50)) and sheet((50, -20)) and sheet((417, 50))
