"""Pinned top-level assemblies must retain both BOM members and leader owners."""
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from fake_pdf import draw_bom_pdf

from cadmcp.adapters.solidworks.assembly_drawing import verify_print_source
from cadmcp.adapters.solidworks.compile import compile_model_drawing
from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor, _assembly_transform_data
from cadmcp.changeset import _sha256
from cadmcp.detailing import plan_assembly_drawing
from cadmcp.ir import AssemblySpec, DrawingSpec
from cadmcp.ir.assembly_resolve import SourceInfo, resolve_assembly
from cadmcp.ir.resolve import Box, ResolvedRef


def recipe(tmp_path, balloons=True):
    components = []
    for name, source, x, angle in (("left", "Lug", -20, 0), ("right", "Lug", 20, 90), ("center", "Stop", 0, 0)):
        file = tmp_path / (source + ".SLDPRT")
        file.write_bytes(source.encode())
        components.append(dict(id=name, source="file:" + file.name,
                               expected_native=dict(sha256=_sha256(file), configuration="Default"),
                               place=dict(mode="fixed", offset=[x, 0, 0], rotate=[0, 0, angle])))
    spec = AssemblySpec(name="Unit", part_no="A01", title="Assembly", components=components)

    def part(source):
        name = source[5:-7]
        return SourceInfo(source, "part", name, name, "Steel", .1, Box(-5, 5, -6, 6, 0, 8),
                          {"CS_Origin": ResolvedRef("CS_Origin", "csys", (0, 0, 0))},
                          native_configuration="Default")

    model = resolve_assembly(spec, part)
    plan = plan_assembly_drawing(DrawingSpec(model=spec.name, sheet="A3", scale=1.,
                                            sections="none", dimensions="none", balloons=balloons), model)
    args = compile_model_drawing(plan, tmp_path / "Unit.SLDASM", model, {}, "cut")[-1].args
    expected = args["print_plan"]["assembly_source"]["pinned_bom"]
    assert {item: row["instances"] for item, row in expected.items()} == {
        str(r["item"]): r["instances"] for r in plan.bom}
    assert {item: row["balloon"] for item, row in expected.items() if row["balloon"]} == {
        str(b["item"]): b["instance"] for b in plan.balloons}
    return args


def native(source):
    path = Path(source["path"])

    def occurrence(row):
        file = str(path.parent / row["file"])
        doc = NS(GetPathName=lambda: file, GetSaveFlag=lambda: False)
        return NS(Name2="Native-" + row["instance"], ReferencedConfiguration=row["configuration"],
                  Transform2=NS(ArrayData=_assembly_transform_data(row["transform"])), IsFixed=lambda: True,
                  GetPathName=lambda: file, GetModelDoc2=lambda: doc, IsSuppressed=lambda: False)

    parts = {p["instance"]: occurrence(p) for p in source["poses"]}
    assembly = NS(GetPathName=lambda: str(path), GetComponents=lambda _: list(reversed(parts.values())),
                  ConfigurationManager=NS(ActiveConfiguration=NS(Name="Default")))
    rows = source["pinned_bom"]
    members = {k: [parts[i] for i in v["instances"]] for k, v in rows.items()}
    owners = {k: parts[v["balloon"]] for k, v in rows.items() if v["balloon"]}
    order = list(reversed(members))
    cells = [[k, "Title" + k, str(len(members[k]))] for k in order] + [["Item", "Part No", "Qty"]]
    visible = NS(Visible=1, Layer="")
    table = NS(Type=2, GetAnnotation=lambda: visible, TotalColumnCount=3, TotalRowCount=len(cells),
               GetHeaderStyle=lambda: 2, GetHeaderCount=lambda: 1, ColumnHidden=lambda _: False,
               RowHidden=lambda _: False, DisplayedText2=lambda r, c, _: cells[r][c],
               GetComponents2=lambda i, cfg: members[order[i]] if cfg == "Default" else (),
               BomFeature=NS(TableType=2, GetConfigurationCount=lambda _: 1, GetReferencedModelName=lambda: str(path)))
    notes = []
    for item in owners:
        ann = NS(Visible=1, Layer="", IsDangling=lambda: False,
                 GetAttachedEntities3=lambda k=item: [NS(GetComponent=lambda: owners[k])])
        notes.append(NS(IsBomBalloon=lambda: True, GetText=lambda k=item: k, GetAnnotation=lambda a=ann: a,
                        GetNext=lambda i=len(notes)+1: notes[i] if i < len(notes) else None))
    view = NS(Name="Front", ReferencedDocument=assembly, ReferencedConfiguration="Default",
              GetTableAnnotations=lambda: (), GetFirstNote=lambda: notes[0] if notes else None)
    sheet = NS(GetTableAnnotations=lambda: [table])
    ex = SwExecutor.__new__(SwExecutor)
    ex.model = NS(GetViews=lambda: [[sheet, view]])
    ex._qi = lambda obj, iface: obj
    ex.c = NS()
    return ex, parts, members, owners, notes, cells


@pytest.mark.parametrize("fault", [None, "row", "other_part", "same_part", "pose", "config", "missing",
                                   "dangling", "extra", "duplicate", "qty", "no_balloons"])
def test_saved_members_and_exact_balloon_attachment(tmp_path, fault):
    source = recipe(tmp_path, fault != "no_balloons")["print_plan"]["assembly_source"]
    ex, parts, members, owners, notes, cells = native(source)
    bindings = {}
    verify_print_source(ex, source, capture=bindings)
    pair, = [k for k in members if len(members[k]) == 2]
    single, = [k for k in members if k != pair]
    if fault == "row":
        members[pair][0], members[single][0] = members[single][0], members[pair][0]
    if fault == "other_part":
        owners[pair], owners[single] = owners[single], owners[pair]
    if fault == "same_part":
        owners[pair] = next(p for p in members[pair] if p is not owners[pair])
    if fault in ("pose", "config"):
        copy = owners[pair] = NS(**vars(owners[pair]))
        if fault == "pose":
            copy.Transform2 = parts["center"].Transform2
        else:
            copy.ReferencedConfiguration = "Other"
    if fault == "missing":
        notes.pop()
    if fault == "dangling":
        notes[0].GetAnnotation().IsDangling = lambda: True
    if fault == "extra":
        annotation = notes[0].GetAnnotation()
        prior = annotation.GetAttachedEntities3()
        annotation.GetAttachedEntities3 = lambda: prior * 2
    if fault == "duplicate":
        cells[1][0] = cells[0][0]
    if fault == "qty":
        cells[1][2] = "9"
    if fault not in (None, "no_balloons"):
        with pytest.raises(OpFailed, match="BOM"):
            verify_print_source(ex, dict(source, bindings=bindings))
        return
    members[pair].reverse()
    proof = {}
    assert verify_print_source(ex, dict(source, bindings=bindings), bom_checks=proof) == "Default"
    assert sorted(proof[pair]["occurrences"]) == ["Native-left", "Native-right"]
    assert proof[pair]["balloon_owner"] == (None if not owners else owners[pair].Name2)


@pytest.mark.parametrize("after_reopen", [True, False])
def test_other_view_cannot_swap_the_same_parts_under_the_same_model_path(tmp_path, after_reopen):
    source = recipe(tmp_path)["print_plan"]["assembly_source"]
    ex, _, _, _, _, _ = native(source)
    other, parts, _, _, _, _ = native(source)
    sheet, = ex.model.GetViews()
    view = other.model.GetViews()[0][1]
    view.GetFirstNote = lambda: None
    sheet.append(view)
    ex.model.GetViews = lambda: [sheet]
    bindings = {}
    if after_reopen:
        verify_print_source(ex, source, capture=bindings)
    parts["left"].Transform2, parts["right"].Transform2 = parts["right"].Transform2, parts["left"].Transform2
    with pytest.raises(OpFailed, match="changed placement"):
        verify_print_source(ex, dict(source, bindings=bindings))


@pytest.mark.parametrize("fault", [None, "offset", "wrong_tip", "missing_circle", "no_leader",
                                   "no_native_tip", "reopened_owner", "late_row"])
def test_pinned_balloon_print_and_last_check_before_publication(tmp_path, monkeypatch, fault):
    args = recipe(tmp_path)
    plan = args["print_plan"]
    ex, _, members, owners, _, _ = native(plan["assembly_source"])
    ex.readback = {}
    ex.saved_path = tmp_path / "Unit.SLDDRW"
    ex.c = NS(swSaveAsOptions_Silent=1, swSaveAsOptions_Copy=2)
    dest = ex.saved_path.with_suffix(".pdf")
    dest.write_bytes(b"prior PDF")
    centers = [(40, 100), (40, 120)]
    labels = list(owners)
    balloons = [dict(page=1, sheet="Sheet", view="Front", name="N"+item, item=item, position_mm=[x, y],
                     native_tip_mm=[70, y]) for item, (x, y) in zip(labels, centers, strict=True)]
    if fault == "no_native_tip":
        balloons[0].pop("native_tip_mm")

    def swap(mapping):
        a, b = labels
        mapping[a], mapping[b] = mapping[b], mapping[a]

    def save(path, *_):
        delta = {"offset": .04, "wrong_tip": 4}.get(fault, 0)
        leaders = [((x+2.5, y), (70+delta, y)) for x, y in centers]
        draw_bom_pdf(path, inner_frame=True, balloon_labels=labels,
                     balloon_centers=centers[0:1] if fault == "missing_circle" else centers,
                     leaders=leaders[0:1] if fault == "no_leader" else leaders)
        return 0

    def technical():
        if fault == "late_row":
            swap(members)
        return ()

    # Keep actual source, occurrence, visible owner, PDF circle, item, leader and
    # publication checks. Isolate unrelated view, properties and BOM text layout.
    ex.model.SaveAs3 = save
    ex.model.Extension = NS(CustomPropertyManager=lambda _: NS(GetNames=lambda: []))
    ex._reopen_saved_drawing = lambda: swap(owners) if fault == "reopened_owner" else None
    ex.drawing_technical_notes = technical
    ex.drawing_title_metadata_cells = ex.drawing_title_treatment_cells = lambda: ()
    ex.drawing_shaft_bore_depths = ex.drawing_pocket_floor_finishes = lambda: ()
    ex._saved_broken_tube_print_plan = lambda: None
    ex.drawing_hole_notes = lambda: ()
    ex.drawing_bom_table_layouts = lambda: [{}]
    cells = [dict(item=item, field=field, expected=value, printed=value, header=False, status="verified")
             for item, row in plan["workspace_bom_cells"].items() for field, value in row.items()]
    base = "cadmcp.adapters.solidworks."
    monkeypatch.setattr(base + "executor.inspect_drawing_pdf", lambda *a, **kw: {})
    monkeypatch.setattr(base + "executor.verify_bom_print", lambda *a: [dict(content=dict(cells=cells))])
    monkeypatch.setattr(base + "bom_balloon_repair.locations", lambda *a, **kw: balloons)
    monkeypatch.setattr(base + "section_floor_dimension.read", lambda *a, **kw: [])
    monkeypatch.setattr(base + "shaft_diameter_tolerance.read", lambda *a, **kw: [])
    if fault not in (None, "offset"):
        with pytest.raises(OpFailed, match="BOM"):
            ex.op_export(**args)
        assert dest.read_bytes() == b"prior PDF"
        return
    proof = ex.op_export(**args)["inspection"]["pinned_bom_checks"]
    for item, row in proof.items():
        assert row["printed_tip_error_mm"] == pytest.approx(.04 if fault == "offset" else 0)
        assert row["balloon_owner"] == owners[item].Name2
    assert dest.read_bytes().startswith(b"%PDF")
