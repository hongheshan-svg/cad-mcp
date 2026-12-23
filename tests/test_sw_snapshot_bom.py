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


@pytest.mark.parametrize("fault", [
    "duplicate_number", "hidden_row", "extra_sheet", "print_configuration", "no_configuration", "wrong_assembly",
])
def test_bom_read_rejects_unconfirmed_table_or_configuration(tmp_path, fault):
    s = _drawing(tmp_path)
    cfg = "AsShown"
    item, other = s.owners
    owner = s.owners[item]
    ann = s.notes[0].GetAnnotation()
    if fault == "duplicate_number":
        s.cells[1][0] = s.cells[0][0]
    elif fault == "hidden_row":
        s.table.RowHidden = lambda row: row == 0
    elif fault == "extra_sheet":
        views = s.ex.model.GetViews()
        s.ex.model.GetViews = lambda: views*2
    elif fault == "print_configuration":
        cfg = "Different"
    elif fault == "no_configuration":
        cfg = ""
    elif fault == "wrong_assembly":
        s.ex.native_references = lambda **kw: ([tmp_path/"Other.SLDASM"], [])
    with pytest.raises(CadError):
        s.adapter.read_drawing_bom(s.drawing, s.assembly, cfg)
    assert not s.events or s.events[-1] == ("close", s.assembly)


def test_regular_bom_read_does_not_require_one_balloon_per_row(tmp_path):
    s = _drawing(tmp_path)
    s.notes.clear()
    rows = s.adapter.read_drawing_bom(s.drawing, s.assembly, "AsShown")
    assert len(rows) == 2 and all(not row.balloon_targets for row in rows)
