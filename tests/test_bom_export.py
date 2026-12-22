import csv
import json
from pathlib import Path
import zipfile

import pytest
from cast_bracket import cast_base
from cylinder_station import ASSEMBLY, BASE_PLATE, MOUNT_PLATE
from weld_base import weld_base

from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec


def test_stock_distinguishes_material_and_source_when_drawing_numbers_repeat():
    from cadmcp import bom_export as bx
    from cadmcp.ir.resolve import resolve_part

    root = bx.Node("asm:Frame", "assembly", "Frame", "机架")
    for name, mat, qty in (("Cover", "透明PVC", 2), ("Panel", "Q235", 3), ("Cover", "透明PVC", 5)):
        part = resolve_part(PartSpec(name=name, part_no="Shared", title="封板", material=mat,
                                     base={"type": "extrude", "profile": {"shape": "rect", "width": 430,
                                                                         "height": 260}, "thickness": 8}))
        root.children.append((bx.Node(f"part:{name}", "part", part.part_no, part.title, material=mat, part=part), qty))
    coder = bx.Coder()
    rows = bx.multilevel(root, coder)
    assert [(r["material"], r["total_qty"]) for r in bx.summary(rows)] == [("透明PVC", 7), ("Q235", 3)]
    detail, totals = bx.raw_materials(rows)
    assert [(r["spec"], r["qty"]) for r in detail] == [("透明PVC板 δ8", 7), ("钢板 δ8", 3)]
    assert {r["material"]: r["amount"] for r in totals} == pytest.approx({"透明PVC": .8316, "Q235": .3564}, abs=5e-4)
    assert any(f["rule"] == "B008" and f["severity"] == "error" for f in bx.check(rows, coder, None))


def _top(svc, tmp_path, code_map=None):
    svc.change_begin("BOM")
    for d in (BASE_PLATE, MOUNT_PLATE, weld_base(), cast_base()):
        svc.build(PartSpec.model_validate(d))
    svc.build(AssemblySpec.model_validate(ASSEMBLY))
    top = {"name": "M01-000_Machine", "part_no": "M01-000", "title": "推料机",
           "components": [{"id": "frame", "source": f"part:{weld_base()['name']}"},
                          {"id": "st1", "source": f"asm:{ASSEMBLY['name']}"},
                          {"id": "st2", "source": f"asm:{ASSEMBLY['name']}", "place": {"offset": [400, 0, 0]}},
                          {"id": "cb", "source": "part:CB1", "place": {"offset": [0, 400, 0]}}],
           "bom_extras": [{"source": "lib:SHCS-M8x16", "qty": 8, "note": "机架固定"}]}
    svc.build(AssemblySpec.model_validate(top))
    for n in (BASE_PLATE["name"], MOUNT_PLATE["name"], "CB1"):
        svc.build(DrawingSpec.model_validate({"model": n}))
    if code_map:
        p = tmp_path / "codes.csv"
        p.write_text("图号,物料编码\n" + "".join(f"{k},{v}\n" for k, v in code_map.items()), encoding="utf-8-sig")
        svc.policy.bom_code_map = p
    return top


def test_multilevel_summary_purchase_raw(svc, tmp_path):
    top = _top(svc, tmp_path)
    r = svc.export_bom(top["name"])
    assert r["files"][0].endswith(".xlsx")
    with zipfile.ZipFile(r["files"][0]) as z:
        assert len([n for n in z.namelist() if n.startswith("xl/worksheets/")]) == 5
        assert "多级BOM" in z.read("xl/workbook.xml").decode()
    ml = {x["seq"]: x for x in r["multilevel"]}
    assert ml[""]["part_no"] == "M01-000"
    st = [x for x in r["multilevel"] if x["part_no"] == "CS01-000"]
    assert len(st) == 1 and st[0]["qty"] == 2                       # 两个相同子装配合并为一行，用量 2
    cyl = next(x for x in r["bom"] if x["part_no"].startswith("CYL-SC32x50"))
    assert cyl["total_qty"] == 2                                     # 每个工位 1 个 × 2
    screw = next(x for x in r["bom"] if x["part_no"].startswith("SHCS-M6x20"))
    assert screw["total_qty"] == 4
    assert any(x["part_no"] == "CB-01-M" and x["make_buy"] == "外协" for x in r["purchase"])  # 铸件毛坯外协
    forms = {x["form"] for x in r["raw_material"]}
    assert {"板材", "型材"} <= forms                                  # 机加工板 + 焊接件型材
    base_plate = next(x for x in r["raw_material"] if BASE_PLATE["part_no"] in x["parts"])
    assert base_plate["qty"] == 2                                    # 两个工位各一块底板
    rules = {f["rule"] for f in r["findings"]}
    assert "B002" in rules                                           # 焊接机架/总装没出图


def test_imported_bom_source_follows_nested_occurrences_and_exact_paths(svc, tmp_path):
    from cadmcp.changeset import ChangeSession, _sha256
    from cadmcp.learn.review import imported_bom_sources
    from cadmcp.native_bom import NativeBomOccurrence

    source = tmp_path / "archive"
    first, second = (source / line / "Support.mprt" for line in ("LineA", "LineB"))
    for file in (first, second):
        file.parent.mkdir(parents=True)
        file.write_text(file.parent.name, encoding="utf-8")
    svc.policy.read_allow.append(source)
    session = ChangeSession.begin(svc.policy, "Sources", svc._target().id, [str(source)])
    a, b = (session.work / file.relative_to(source) for file in (first, second))
    p1 = NativeBomOccurrence(a, "part", "Support-1", "Short", {})
    p2 = NativeBomOccurrence(b, "part", "Support-1", "Long", {})
    stations = tuple(NativeBomOccurrence(session.work / f"Station{i}.masm", "assembly", f"Station-{i}", "Production", {},
                                         children=(part,)) for i, part in enumerate((p1, p1, p2), 1))
    root = NativeBomOccurrence(session.work / "Line.masm", "assembly", "Line", "Current", {}, children=stations)
    checked = {a: _sha256(a), b: _sha256(b)}
    copy = session.src / b.relative_to(session.work)
    copy.chmod(0o644)
    copy.write_text("changed snapshot", encoding="utf-8")

    matched, changed = imported_bom_sources(session, svc._target().adapter, root, checked, ())
    assert (matched["source_file"], matched["configuration"], matched["quantity"], matched["status"]) == (
        str(first), "Short", 2, "matches_import")
    assert matched["occurrence_paths"] == [["Station-1", "Support-1"], ["Station-2", "Support-1"]]
    assert (changed["source_file"], changed["configuration"], changed["quantity"], changed["status"]) == (
        str(second), "Long", 1, "snapshot_changed")
    assert changed["native_sha256"] == _sha256(second) and "source_sha256" not in changed


def test_assembly_review_distinguishes_specification_bom_from_native_evidence(svc, tmp_path):
    top = _top(svc, tmp_path)
    result = svc.prepare_review(assemblies=[top["name"]])
    report, = json.loads(Path(result["evidence"]).read_text(encoding="utf-8"))["assemblies"]
    bom, = report["boms"]
    assert report["interference"]["status"] == "incomplete"
    assert bom["status"] == "incomplete" and bom["source"] == "specification"
    assert (Path(result["report"]).parent / bom["workbook"]).is_file()
    assert "原材料汇总" in zipfile.ZipFile(Path(result["report"]).parent / bom["workbook"]).read("xl/workbook.xml").decode()


def test_default_review_covers_top_assembly_and_subassemblies_with_drawings(svc, tmp_path):
    top = _top(svc, tmp_path)
    top_name, child_name = top["name"], ASSEMBLY["name"]
    first = svc.prepare_review()
    report = json.loads(Path(first["evidence"]).read_text(encoding="utf-8"))
    assert report["assembly_review_scope"] == "automatic"
    assert [row["name"] for row in report["assemblies"]] == [top_name]
    assert report["missing_assembly_drawings"] == first["missing_assembly_drawings"] == [
        {"name": top_name, "part_no": top["part_no"], "file": str(svc._get(top_name).file)}]
    assert "配套工程图待确认的装配" in Path(first["report"]).read_text(encoding="utf-8")

    svc.build(DrawingSpec(model=child_name))
    expanded = svc.prepare_review()
    assert expanded["assemblies"] == 2 and expanded["missing_assembly_drawings"] == first["missing_assembly_drawings"]
    child_only = svc.prepare_review(assemblies=[child_name])
    assert child_only["assemblies"] == 1 and child_only["missing_assembly_drawings"] == []
    drawings_only = svc.prepare_review(assemblies=[])
    assert "assemblies" not in drawings_only and drawings_only["missing_assembly_drawings"] == []

    svc.build(DrawingSpec(model=top_name))
    completed = svc.prepare_review()
    assert completed["assemblies"] == 2 and completed["missing_assembly_drawings"] == []
    assert "配套工程图待确认的装配" not in Path(completed["report"]).read_text(encoding="utf-8")


def test_erp_profile_and_code_map(svc, tmp_path):
    top = _top(svc, tmp_path, code_map={"M01-000": "1.01.0001", BASE_PLATE["part_no"]: "1.02.0007"})
    r = svc.export_bom(top["name"], profile="erp", fmt="csv")
    rows = list(csv.reader(open(r["files"][0], encoding="utf-8-sig")))
    assert rows[0][:3] == ["父项物料编码", "子项物料编码", "子项名称"]
    assert all(row[0] for row in rows[1:])                           # erp 格式不含根行，每行都有父项
    bp = next(row for row in rows if row[1] == "1.02.0007")
    assert bp[0] == "CS01-000"                                       # 父项（未建档）用规则生成的编码
    assert any(row[0] == "1.01.0001" for row in rows)
    assert any(f["rule"] == "B005" for f in r["findings"])
    assert {p.name for p in map(__import__("pathlib").Path, r["files"])} >= {"M01-000_Machine_BOM.csv",
                                                                             "M01-000_Machine_purchase.csv"}


def test_custom_profile_rejects_unknown_field(svc, tmp_path):
    import pytest

    from cadmcp.errors import CadError
    top = _top(svc, tmp_path)
    svc.policy.bom_profiles = {"mine": {"columns": [["编码", "code"], ["X", "nope"]]}}
    with pytest.raises(CadError):
        svc.export_bom(top["name"], profile="mine")
    svc.policy.bom_profiles = {"mine": {"columns": [["编码", "code"], ["数量", "total_qty"]]}}
    assert svc.export_bom(top["name"], profile="mine")["ok"]


def test_bom_follows_drawing_item_numbers(svc, tmp_path):
    top = _top(svc, tmp_path)
    svc.build(DrawingSpec.model_validate({"model": ASSEMBLY["name"]}))
    plan = svc._get(ASSEMBLY["name"] + "_DRW").resolved
    drawing = {r["part_no"]: r["item"] for r in plan.bom}
    r = svc.export_bom(top["name"])
    station = next(x for x in r["multilevel"] if x["part_no"] == "CS01-000")
    kids = [x for x in r["multilevel"] if x["seq"].startswith(station["seq"] + ".") and x["seq"].count(".") == 1]
    for x in kids:  # 工位下一层的序号 = 工位装配图上的序号
        assert x["seq"] == f"{station['seq']}.{drawing[x['part_no']]}"
    assert [int(x["seq"].split(".")[1]) for x in kids] == sorted(drawing.values())
    cyl = next(x for x in r["bom"] if x["part_no"].startswith("CYL-SC32x50"))
    assert f"CS01-000（序号{drawing[cyl['part_no']]}）" in cyl["note"]


def test_review_parts_only_drawing_distinguishes_members_and_printed_quantities():
    from cadmcp.native_bom import reconcile_parts_only_drawing, review_parts_only_drawing

    def member(file, instance, active=True):
        return {"file": file, "configuration": "Default", "instance": instance, "active": active, "part_no": "B03"}

    rows = [
        {"item": "1", "label": "Panel", "quantity": "1", "members": [
            member("panel.sldprt", "door-1/panel-1"), member("panel.sldprt", "door-2/panel-1"),
            member("panel.sldprt", "door-3/panel-1", False),
        ]},
        {"item": "2", "label": "Control plate", "quantity": "1", "members": [
            {**member("control.sldprt", "control-1"), "model_hidden": True},
        ]},
    ]
    review = review_parts_only_drawing(rows, [{"item": "1", "occurrences": ["door-1/panel-1"]},
                                              {"item": "2", "occurrences": ["door-1/panel-1"]}])
    assert [(r["drawing_qty"], r["active_qty"], r["inactive_qty"]) for r in review["rows"]] == [(1, 2, 1), (1, 1, 0)]
    assert [f["kind"] for f in review["findings"]] == ["quantity_mismatch", "duplicate_part_number", "hidden_members_without_balloon"]
    assert review["findings"][1]["items"] == [1, 2]
    assert review["linked_balloon_items"] == [1]
    assert review["items_without_verified_balloon"] == [2]
    verified = review_parts_only_drawing(rows, [{"item": "2", "occurrences": ["control-1"]}])
    assert not any(f["kind"] == "hidden_members_without_balloon" for f in verified["findings"])
    assembly = [(Path("panel.sldprt"), "Default", "door-1/panel-1"),
                (Path("other/panel.sldprt"), "Default", "door-2/panel-1"),
                (Path("control.sldprt"), "Default", "control-1")]
    audit = reconcile_parts_only_drawing({**review, "configuration": "Default"}, "Default", assembly)
    assert audit["matched_occurrences"] == 2
    assert [f["kind"] for f in audit["findings"][-2:]] == [
        "drawing_members_outside_assembly", "assembly_members_missing_from_table"]



def test_mass_summary_uses_full_precision_and_preserves_unknowns():
    from cadmcp import bom_export as bx

    root = bx.Node("asm:Line", "assembly", "Line", "机架")
    for i, (mass, qty) in enumerate(((.21748372614053, 60), (.21752, 90))):
        part = bx.Node(f"part:Mount{i}", "part", "J", "安装座", unit_mass_kg=mass)
        root.children.append((part, qty))

    def exported():
        row, = bx.summary(bx.multilevel(root, bx.Coder()))
        assert "_masses" not in row
        return row["unit_mass_kg"], row["total_mass_kg"]

    assert exported() == (.2175, 32.626)
    part.unit_mass_kg = .25
    assert exported() == (None, 35.549)
    part.unit_mass_kg = None
    assert exported() == (None, None)
