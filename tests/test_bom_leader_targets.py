from pathlib import Path

import pytest

from cadmcp.bom_export import Node
from cadmcp.errors import CadError
from cadmcp.native_bom import (DrawingBomRow, NativeBomOccurrence, bind_drawing_balloons,
                                drawing_bom_rows, reconcile_drawing_bom)


def check(balloons):
    child = NativeBomOccurrence(Path("cap"), "part", "product-1/cap-1", "default", {})
    product = NativeBomOccurrence(Path("product"), "assembly", "product-1", "v2", {}, children=(child,))
    pad = NativeBomOccurrence(Path("pad"), "part", "pad-1", "default", {})
    root = NativeBomOccurrence(Path("station"), "assembly", "station", None, {}, children=(product, pad))
    bom = Node(root.label, "assembly", "station", "station")
    rows = []
    for item, node in enumerate(root.children, 3):
        code = node.file.stem
        bom.children.append((Node(node.label, node.kind, code, code), 1))
        rows.append(DrawingBomRow(item, code, 1, node.file, node.configuration, (node.instance,)))
    return drawing_bom_rows(reconcile_drawing_bom(root, bom, bind_drawing_balloons(rows, balloons)))


def test_repeated_item_across_views_and_nested_leader():
    assert "balloon_targets" not in check([])[0]
    data = [dict(view="rear", item="3", occurrences=["product-1/cap-1"]),
            dict(view="front", item="3", occurrences=["product-1"])]
    proof = check(data)[0]["balloon_targets"]
    assert proof == [{"view": "front", "occurrences": ["product-1"]},
                     {"view": "rear", "occurrences": ["product-1/cap-1"]}]
    assert proof == check(reversed(data))[0]["balloon_targets"]


@pytest.mark.parametrize(("item", "paths"), [
    ("3", []), ("5", ["pad-1"]), ("3", ["pad-1"]), ("?", ["product-1"]),
    ("3", ["product-1/old-1"]), ("3", ["product-10/cap-1"]), ("3", ["cap-1"]),
    ("3", ["product-1/cap-1", "pad-1"]), ("4", ["product-1/cap-1"]),
])
def test_reject_detached_wrong_row_or_inactive_target(item, paths):
    with pytest.raises(CadError, match="balloon"):
        check([dict(view="front", item="3", occurrences=["product-1"]),
               dict(view="rear", item=item, occurrences=paths)])


def test_sw_table_reader_collects_visible_leaders_across_sheets(tmp_path):
    from types import SimpleNamespace as Obj

    from cadmcp.adapters.solidworks.bom import read_drawing

    assembly = tmp_path / "station.SLDASM"
    product = Obj(Name2="product-1", ReferencedConfiguration="v2",
                  GetModelDoc2=lambda: Obj(GetPathName=lambda: str(tmp_path / "product.SLDASM")))
    feature = Obj(TableType=2, GetConfigurationCount=lambda _: 1, GetReferencedModelName=lambda: str(assembly))
    cells = [["item", "part no", "qty"], ["3", "product", "1"]]
    table = Obj(Type=2, BomFeature=feature, GetAnnotation=lambda: True, GetHeaderStyle=lambda: 1,
                GetHeaderCount=lambda: 1, TotalRowCount=2, TotalColumnCount=3, ColumnHidden=lambda _: False,
                RowHidden=lambda _: False, DisplayedText2=lambda i, j, _: cells[i][j],
                GetComponents2=lambda i, config: [product])
    targets = [Obj(Name2="product-1/cap-1")]
    note = Obj(IsBomBalloon=lambda: True, GetAnnotation=lambda: True, GetNext=lambda: None, GetText=lambda: "3")
    sheets = [[Obj(GetTableAnnotations=lambda: [table])],
              [Obj(GetTableAnnotations=lambda: []),
               Obj(Name="side", GetTableAnnotations=lambda: [], GetFirstNote=lambda: note)]]
    ex = Obj(model=Obj(GetViews=lambda: sheets), _qi=lambda obj, _: obj, _k=lambda _, default: default,
             _native_annotation_visible=bool, _native_annotation_targets=lambda _: targets)
    rows = read_drawing(ex, assembly, "station")
    assert rows[0].balloon_targets == (("side", ("product-1/cap-1",)),)
    targets.append(Obj())
    with pytest.raises(CadError, match="unbound"):
        read_drawing(ex, assembly, "station")
