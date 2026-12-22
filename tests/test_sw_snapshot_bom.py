"""Cold, single-sheet BOM checks do not rely on the drawing writer's in-memory plan."""
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from cadmcp.adapters.solidworks.adapter import SolidWorksAdapter
from cadmcp.errors import CadError
from cadmcp.native_bom import DrawingBomRow
from test_sw_pinned_bom import native, recipe


def _drawing(tmp_path):
    source = recipe(tmp_path)["print_plan"]["assembly_source"]
    ex, parts, members, owners, notes, cells = native(source)
    assembly = Path(source["path"])
    drawing = assembly.with_suffix(".SLDDRW")
    sheet, view = ex.model.GetViews()[0]
    ex.model.GetSheetNames = lambda: ["Trial"]
    sheet.GetName2 = lambda: "Trial"
    model = view.ReferencedDocument
    model.ConfigurationManager.ActiveConfiguration.Name = view.ReferencedConfiguration = "AsShown"
    table = sheet.GetTableAnnotations()[0]
    get = table.GetComponents2
    table.GetComponents2 = lambda index, cfg: get(index, "Default") if cfg == "AsShown" else ()
    for row in cells[:-1]:
        name = Path(members[row[0]][0].GetPathName()).stem
        row[1] = name
        row.extend([name + " title", "Steel"])
    cells[-1][:] = ["序号", "代号", "数量", "名称(快照)", "材料"]
    table.TotalColumnCount = len(cells[-1])
    for part in parts.values():
        doc = part.GetModelDoc2()
        name = Path(doc.GetPathName()).stem
        props = dict(PartNo=name, Description=name + " title", Material="Steel")
        doc.Extension = NS(CustomPropertyManager=lambda scope, p=props: NS(
            GetNames=lambda: () if scope else tuple(p), Get6=lambda key, cached: (2, p[key], p[key], True, False)))
    for index, note in enumerate(notes):
        note.IsStackedBalloon = lambda: False
        note.GetBalloonStyle = lambda: 1
        note.GetBalloonSize = lambda: 0
        ann = note.GetAnnotation()
        ann.GetName = lambda i=index: f"Note{i}"
        ann.GetAttachedEntityTypes = lambda: [1]
        ann.GetLeaderCount = lambda: 1
        ann.GetLeaderPointsAtIndex = lambda i: [0., .02, 0., .05, .08, 0.]
    adapter = object.__new__(SolidWorksAdapter)
    adapter._open_documents = lambda: {}
    adapter._close_opened_documents = nullcontext
    ex.native_references = lambda **kw: ([assembly], [])
    events = []
    state = NS(adapter=adapter, assembly=assembly, drawing=drawing, parts=parts, owners=owners, members=members,
               model=model, view=view, ex=ex, table=table, cells=cells, notes=notes, events=events, switch=False)

    @contextmanager
    def open_document(file):
        events.append(("open", file))
        try:
            if file == assembly:
                yield NS(model=model, native_references=lambda **kw: ([], []))
            else:
                assert file == drawing
                if state.switch:
                    model.ConfigurationManager.ActiveConfiguration.Name = "Other"
                yield ex
        finally:
            events.append(("close", file))

    adapter._native_document = open_document
    return state


def test_snapshot_reads_displayed_values_and_owner_of_each_visible_leader(tmp_path):
    s = _drawing(tmp_path)
    rows = s.adapter.read_snapshot_bom(s.drawing, s.assembly, configuration="AsShown")
    assert len(rows) == 2 and sum(row.qty for row in rows) == 3
    for row in rows:
        owner = s.owners[str(row.item)]
        label = Path(owner.GetPathName()).stem
        assert row == DrawingBomRow(row.item, label, len(s.members[str(row.item)]), Path(owner.GetPathName()),
                                    "Default", tuple(p.Name2 for p in s.members[str(row.item)]),
                                    label+" title", "Steel", balloon_targets=(("Front", (owner.Name2,)),))
    assert s.events == [("open", s.assembly), ("open", s.drawing), ("close", s.drawing), ("close", s.assembly)]


@pytest.mark.parametrize("fault", [
    "wrong_row", "wrong_file_same_name", "wrong_pose_same_name", "other_config", "missing", "hidden", "dangling",
    "no_line", "zero_length", "two_lines", "two_attached", "duplicate_number", "qty", "duplicate_member",
    "part_no", "title", "material", "hidden_column", "hidden_row", "suppressed", "floating", "extra_sheet",
    "view_configuration", "print_configuration", "no_configuration", "switched", "wrong_assembly",
    "drawing_loaded", "component_loaded",
])
def test_snapshot_cannot_accept_unconfirmed_balloon_table_or_configuration(tmp_path, fault):
    s = _drawing(tmp_path)
    cfg = "AsShown"
    item, other = s.owners
    owner = s.owners[item]
    ann = s.notes[0].GetAnnotation()
    if fault == "wrong_row":
        s.owners[item] = s.owners[other]
    elif fault == "wrong_file_same_name":
        copy = s.owners[item] = NS(**vars(owner))
        copy.GetPathName = s.owners[other].GetPathName
    elif fault == "wrong_pose_same_name":
        copy = s.owners[item] = NS(**vars(owner))
        copy.Transform2 = s.owners[other].Transform2
    elif fault == "other_config":
        copy = s.owners[item] = NS(**vars(owner))
        copy.ReferencedConfiguration = "Different"
    elif fault == "missing":
        s.notes.pop()
    elif fault == "hidden":
        ann.Visible = 0
    elif fault == "dangling":
        ann.IsDangling = lambda: True
    elif fault == "no_line":
        ann.GetLeaderCount = lambda: 0
    elif fault == "zero_length":
        ann.GetLeaderPointsAtIndex = lambda i: (0.,)*6
    elif fault == "two_lines":
        ann.GetLeaderCount = lambda: 2
    elif fault == "two_attached":
        entities = ann.GetAttachedEntities3()
        ann.GetAttachedEntities3 = lambda: entities*2
    elif fault == "duplicate_number":
        s.cells[1][0] = s.cells[0][0]
    elif fault in ("part_no", "qty", "title", "material"):
        s.cells[0][{"part_no": 1, "qty": 2, "title": 3, "material": 4}[fault]] = "99"
    elif fault == "duplicate_member":
        group = next(m for m in s.members.values() if len(m) == 2)
        group[1] = group[0]
    elif fault == "hidden_column":
        s.table.ColumnHidden = lambda col: col == 4
    elif fault == "hidden_row":
        s.table.RowHidden = lambda row: row == 0
    elif fault == "suppressed":
        owner.IsSuppressed = lambda: True
    elif fault == "floating":
        owner.IsFixed = lambda: False
    elif fault == "extra_sheet":
        views = s.ex.model.GetViews()
        s.ex.model.GetViews = lambda: views*2
    elif fault == "view_configuration":
        s.view.ReferencedConfiguration = "Different"
    elif fault == "print_configuration":
        cfg = "Different"
    elif fault == "no_configuration":
        cfg = ""
    elif fault == "switched":
        s.switch = True
    elif fault == "wrong_assembly":
        s.ex.native_references = lambda **kw: ([tmp_path/"Other.SLDASM"], [])
    elif fault == "drawing_loaded":
        s.adapter._open_documents = lambda: {s.drawing: s.ex.model}
    elif fault == "component_loaded":
        s.adapter._open_documents = lambda: {Path(owner.GetPathName()): owner.GetModelDoc2()}
    with pytest.raises(CadError):
        s.adapter.read_snapshot_bom(s.drawing, s.assembly, configuration=cfg)
    assert not s.events or s.events[-1] == ("close", s.assembly)


@pytest.mark.parametrize("fault", ["none", "missing", "wrong_assembly", "wrong_config", "cycle"])
def test_derived_view_must_resolve_to_the_printed_assembly(tmp_path, fault):
    s = _drawing(tmp_path)
    doc = NS(**vars(s.model))
    base = NS(ReferencedDocument=doc, ReferencedConfiguration="AsShown")
    s.view.ReferencedConfiguration = ""
    s.view.ReferencedDocument = None
    s.view.GetBaseView = lambda: base
    if fault == "none":
        assert len(s.adapter.read_snapshot_bom(s.drawing, s.assembly, configuration="AsShown")) == 2
        return
    if fault == "missing":
        base = None
    elif fault == "wrong_assembly":
        doc.GetPathName = lambda: str(tmp_path/"Other.SLDASM")
    elif fault == "wrong_config":
        base.ReferencedConfiguration = "Other"
    else:
        base = s.view
    with pytest.raises(CadError, match="snapshot view"):
        s.adapter.read_snapshot_bom(s.drawing, s.assembly, configuration="AsShown")


def test_regular_bom_read_does_not_require_one_balloon_per_row(tmp_path):
    s = _drawing(tmp_path)
    s.notes.clear()
    rows = s.adapter.read_drawing_bom(s.drawing, s.assembly, "AsShown")
    assert len(rows) == 2 and all(not row.balloon_targets for row in rows)
