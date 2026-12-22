from copy import deepcopy
from types import SimpleNamespace

import pytest

from cadmcp.design_review import design_review


@pytest.mark.parametrize("link", ['$PRPSHEET:"材料"', '$PRPSHEET:"Material"', '$PRPSHEET:"SW-Material"', '$PRP:"Material"'])
def test_native_material_link_retained_and_checked(monkeypatch, link):
    from cadmcp.adapters.solidworks import title_metadata as tm

    drawing = SimpleNamespace(GetFirstView=lambda: None, GetCurrentSheet=lambda: None)
    executor = SimpleNamespace(_qi=lambda value, kind: value)
    monkeypatch.setattr(tm, "_sheet_notes", lambda *_: [("stock", link, "S45C", (.02, .02))])
    monkeypatch.setattr(tm, "_sheet_format_lines", lambda *_: [])
    monkeypatch.setattr(tm, "_cell_at", lambda *_: (.01, .01, .03, .03))
    cell, = tm._record(executor, drawing, "S", {"Material": "S45C"})
    assert cell["property"] == "Material" and cell["link"] == link and cell["native_value"] == "S45C"
    with pytest.raises(tm.OpFailed, match="Material"):
        tm._record(executor, drawing, "S", {"Material": "SUS304"})


def report():
    hashes = {"part": "a"*64, "asm": "b"*64, "asm.drw": "c"*64, "part.drw": "d"*64}
    drawings = []
    for name in ("asm", "part"):
        path = name + ".drw"
        cells = [dict(property=k, text=v, native_value=v, printed=v, status="verified")
                 for k, v in [("PartNo", "P1"), ("Description", "止挡")]]
        drawings.append(dict(name=path, native=dict(status="verified", native_sha256=hashes.copy(),
                                                   title_metadata_cells=deepcopy(cells)),
                             pdf=dict(status="verified", native_sha256=hashes.copy(), drawing_file=path,
                                      loaded_native_references={path: [name]}, title_metadata_print_checks=cells)))
    proof = dict(file="asm.drw", sha256=hashes["asm.drw"],
                 rows=[dict(item=1, part_no="P1", title="止挡", file="part")])
    bom = dict(status="verified", drawing="asm.drw", native_sha256=hashes, drawing_bom_verification=proof)
    return dict(drawings=drawings, assemblies=[dict(name="A", file="asm", boms=[bom],
                                                   interference=dict(status="pending"))])


def evidence(data):
    return " ".join(design_review(data)[2]["evidence"])


def test_matching_sheet():
    assert "核对 1/1" in evidence(report())


@pytest.mark.parametrize("fault", ["none", "blank", "missing", "native", "print", "unverified", "duplicate", "hash"])
def test_bom_material_needs_the_same_part_and_both_title_cells(fault):
    data = report()
    bom = data["assemblies"][0]["boms"][0]
    bom["drawing_bom_verification"]["rows"][0]["material"] = " " if fault == "blank" else "S45C"
    part = data["drawings"][1]
    cell = dict(property="Material", text="S45C", native_value="S45C")
    if fault != "missing":
        part["native"]["title_metadata_cells"].append(cell.copy())
    printed = dict(cell, printed="S45C", status="verified")
    part["pdf"]["title_metadata_print_checks"].append(printed)
    if fault == "native":
        part["native"]["title_metadata_cells"][-1]["native_value"] = "SUS304"
    elif fault == "print":
        printed["printed"] = "S45"
    elif fault == "unverified":
        printed["status"] = "pending"
    elif fault == "duplicate":
        part["pdf"]["title_metadata_print_checks"].append(dict(printed, text="AL6061"))
    elif fault == "hash":
        part["pdf"]["native_sha256"]["part"] = "0" * 64
    result = evidence(data)
    assert ("材料一致 1/1" if fault == "none" else "材料一致 0/1") in result
    if fault not in ("none", "hash"):
        assert "材料待核" in result and "核对 1/1" in result


@pytest.mark.parametrize("fault,reason", [
    ("hash", "摘要不一致"), ("old", "版本关联待核"), ("print", "图号待核"), ("title", "名称待核"),
    ("duplicate", "图号待核"), ("multiple", "单模型"), ("missing", "单模型"), ("pending", "单模型"),
    ("assembly", "版本关联待核"),
])
def test_inconsistent_companion(fault, reason):
    data = report()
    owner, part = data["drawings"]
    if fault == "hash":
        part["pdf"]["native_sha256"]["part"] = "e"*64
    elif fault == "old":
        owner["native"]["native_sha256"]["asm.drw"] = "e"*64
    elif fault == "assembly":
        owner["pdf"]["native_sha256"]["asm"] = "e"*64
    elif fault == "print":
        part["pdf"]["title_metadata_print_checks"][0]["printed"] = "P2"
    elif fault == "title":
        part["native"]["title_metadata_cells"][1]["text"] = "旧件"
    elif fault == "duplicate":
        data["drawings"].append(deepcopy(part))
        data["drawings"][-1]["native"]["title_metadata_cells"][0]["text"] = "P2"
    elif fault == "multiple":
        part["pdf"]["loaded_native_references"]["part.drw"].append("other")
    elif fault == "missing":
        data["drawings"].pop()
    else:
        part["native"]["status"] = "pending"
    result = evidence(data)
    assert reason in result and "核对 1/1" not in result


@pytest.mark.parametrize("fault", ["none", "absent", "printed", "stale", "native", "unverified"])
def test_quantity_review_distinguishes_bom_from_visible_quantity(fault):
    data = report()
    data["assemblies"][0]["boms"][0]["drawing_bom_verification"]["rows"][0]["qty"] = 4
    part = data["drawings"][1]
    cell = dict(property="Quantity", text="4", native_value="4", link='$PRP:"Quantity"',
                page=1, sheet="A", name="Qty")
    if fault != "absent":
        part["native"]["title_metadata_cells"].append(dict(cell, text="1" if fault == "native" else "4"))
        part["pdf"]["title_metadata_print_checks"].append(
            dict(cell, printed="40" if fault == "printed" else "4",
                 status="pending" if fault == "unverified" else "verified"))
    if fault == "stale":
        part["native"]["native_sha256"]["part"] = "f"*64
    result = evidence(data)
    assert ("数量一致 1/1" if fault == "none" else "数量一致 0/1") in result
    if fault == "absent":
        assert "未回读到关联数量栏" in result


@pytest.mark.parametrize("fault", ["none", "unit", "printed", "page", "link", "extra", "missing",
                                   "wrong_qty", "native", "bounds", "unit_removed"])
def test_fixed_quantity_unit_requires_same_cell_and_verified_print(fault):
    data = report()
    data["assemblies"][0]["boms"][0]["drawing_bom_verification"]["rows"][0]["qty"] = 2
    part = data["drawings"][1]
    cell = dict(property="Quantity", text="2 pcs", native_value="2", link='$PRP:"Quantity"',
                sheet="图纸1", name="细节项目7", page=1, bounds_mm=[301.4, 32., 314., 38.])
    if fault == "unit":
        cell["text"] = "2 kg"
    if fault == "wrong_qty":
        cell.update(native_value="20", text="20 pcs")
    if fault == "native":
        cell["native_value"] = "2 pcs"
    if fault == "link":
        cell.pop("link")
    pdf = dict(cell, printed=cell["text"], status="verified")
    if fault == "printed":
        pdf["printed"] = "2"
    if fault == "unit_removed":
        pdf.update(printed="2", text="2")
    if fault == "page":
        pdf["page"] = 2
    if fault == "bounds":
        pdf["bounds_mm"] = [20., 20., 30., 25.]
    if fault == "extra":
        part["native"]["title_metadata_cells"].append(dict(cell, page=2))
    part["native"]["title_metadata_cells"].append(cell)
    if fault != "missing":
        part["pdf"]["title_metadata_print_checks"].append(pdf)
    assert ("数量一致 1/1" if fault == "none" else "数量一致 0/1") in evidence(data)
