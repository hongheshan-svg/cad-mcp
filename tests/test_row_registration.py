import json
import math

import pytest

from cadmcp.changeset import _sha256
from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
from cadmcp.row_registration import _row
from test_module_board import _module, _write
from test_process_line import call, example


def test_spacing_uses_geometry_instead_of_instance_suffixes():
    out = _row({"last": (10, 24, 0), "first": (0, 0, 0), "middle": (5, 12, 0)})
    assert out["order"] == ["first", "middle", "last"] and out["pitch_mm"] == 13
    for mid in [(5, 12, .2), (0, 0, 0), (4.5, 10.8, 0)]:
        assert _row({"a": (0, 0, 0), "b": mid, "c": (10, 24, 0)})["pitch_mm"] is None


def _plate(path, gauge=False, wrong=False):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakeWire
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakePrism
    from OCP.gp import gp_Ax2, gp_Circ, gp_Dir, gp_Pnt, gp_Vec

    width = 54 if gauge else 64
    part = BRepPrimAPI_MakeBox(gp_Pnt(-89, -width/2, 0), 178, width, 8 if gauge else 12).Shape()
    for x in (-76, 0, 76):
        for y in (-14, 14):
            top = gp_Ax2(gp_Pnt(x + int(wrong), y, 13), gp_Dir(0, 0, -1))
            for radius, depth in ([(3.3, 14)] if gauge else [(3.3, 14), (5.5, 7.8)]):
                # Split cylindrical walls, one annular shoulder.
                circle = gp_Circ(top, radius)
                edges = [BRepBuilderAPI_MakeEdge(circle, a, a+math.pi).Edge() for a in (0., math.pi)]
                face = BRepBuilderAPI_MakeFace(BRepBuilderAPI_MakeWire(*edges).Wire()).Face()
                cutter = BRepPrimAPI_MakePrism(face, gp_Vec(0, 0, -depth)).Shape()
                part = BRepAlgoAPI_Cut(part, cutter).Shape()
    return _write(path, part)


@pytest.fixture
def setup_rows(tmp_path, monkeypatch):
    pytest.importorskip("OCP")
    req = example(tmp_path, monkeypatch)
    root = tmp_path/"ws"
    model = root/"Sample.SLDASM"
    snapshot = root/"positions.json"
    rows = []
    data = dict(model=str(model), source_sha256=_sha256(model), configuration="run",
                missing_active=[], outside_copies=[], occurrences=rows)
    world = matmul(translate(57, 23, -11), rotate_xyz(0, 0, 90))

    def add(name, instances):
        file = root/(name+".sldprt")
        file.write_text(name, encoding="utf-8")
        for i, x in enumerate(instances):
            rows.append(dict(instance=f"{name}-{i}", saved_path=str(file), loaded=str(file),
                             configuration="A", suppressed=False, transform_mm=matmul(world, translate(x, 0, 0))))
        return dict(model=str(file), native_sha256=_sha256(file), configuration="A")

    module = add("work", [44, 0, -44])
    plate = dict(add("plate", [0]), step=_plate(root/"plate.step"))
    support = dict(add("support", [0, 76, -76]), step=_module(root/"support.step", pitch=28, radius=2.5))
    support["step"].pop("outward")
    reg = dict(basis="common origin", module_sha256=module["native_sha256"], plate=plate,
               support=support, support_outward="+z", gauge=dict(part_no="Gauge", material="AL6061",
               surface_treatment="无", thickness_mm=8, margin_mm=13, min_web_mm=7))
    pin = req["service"]["observation"] = dict(basis="one instance per group", assembly=str(model),
        assembly_sha256=_sha256(model), configuration="run", snapshot=str(snapshot), registration=reg,
        module_model=module["model"], module_configuration="A")

    def plan(*, parent=None):
        if parent:
            pin.update(parent=parent, assembly_sha256=_sha256(model))
            data.update(configurations=["run"], source_sha256=pin["assembly_sha256"])
        snapshot.write_text(json.dumps(data), "utf8")
        pin["snapshot_sha256"] = _sha256(snapshot)
        out = call(req)
        if "error" in out:
            return out
        assert not out.get("jobs") and not out["production_release"]
        return out["service"]["observation"]["registration"]

    return root, rows, reg, plan


def test_support_centers_verified_and_gauge_export_separate(setup_rows):
    root, _, reg, plan = setup_rows
    out = plan()
    assert out["modules"]["pitch_mm"] == 44 and out["supports"]["pitch_mm"] == 76
    assert out["different_pitch"] and len(out["matches"]) == 6 and not out["issues"]
    assert out["at_observed_pitch"] == dict(count=3, span_mm=88, fit_verified=False)
    assert out["overlap_checked"] and not out["overlaps"]
    gauge = out["gauge"]
    assert [m["xy_mm"] for m in gauge["projection"]] == [[x, y] for x in (13, 89, 165) for y in (13, 41)]
    assert max(m["error_mm"] for m in gauge["projection"]) < 1e-6
    assert gauge["bore_mm"] == 6.6 and gauge["pair_pitch_mm"] == 28
    assert gauge["job"]["drawing"]["title_block"]["designer"] == "AI"
    reg["gauge"]["built"] = _plate(root/"good.step", gauge=True)
    assert plan()["gauge"]["export_check"]["matched"]
    reg["gauge"]["built"] = _plate(root/"bad.step", gauge=True, wrong=True)
    rejected = plan()["gauge"]
    assert rejected["issues"] == ["export_mismatch"] and "job" not in rejected


def test_misalignment_bad_pose_and_wrong_source_are_blocked(setup_rows):
    root, rows, reg, plan = setup_rows
    rows[-1]["transform_mm"][1][3] += .35
    wrong = plan()
    assert "gauge" not in wrong and "seat_location" in wrong["issues"]
    rows[-1]["transform_mm"][1][3] -= .35
    reg["gauge"]["min_web_mm"] = 11
    assert plan()["gauge"]["issues"] == ["gauge_web"]
    rows[-1]["transform_mm"][3][3] = -1
    assert plan()["error"]["code"] == "SPEC_INVALID"
    (root/"support.sldprt").write_text("new revision", encoding="utf-8")
    assert plan()["error"]["code"] == "CHECKS_NOT_PASSED"


def test_module_rotation_and_colliding_supports_are_not_certified(setup_rows):
    root, rows, reg, plan = setup_rows
    base = rows[0]["transform_mm"]
    rows[0]["transform_mm"] = matmul(base, rotate_xyz(0, 180, 0))
    mixed = plan()
    assert mixed["issues"] == ["module_orientation"] and "gauge" not in mixed
    assert mixed["different_pitch"] is None and not mixed["overlap_checked"]
    rows[0]["transform_mm"] = base
    reg["support"]["step"] = _module(root/"oversize.step", pitch=28, radius=2.5, width=78)
    reg["support"]["step"].pop("outward")
    overlap = plan()
    assert overlap["issues"] == ["support_overlap"] and "gauge" not in overlap
    assert len(overlap["overlaps"]) == 2
