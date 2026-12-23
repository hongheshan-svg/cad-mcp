import inspect
from types import SimpleNamespace

import pytest

from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor


def test_reference_and_outline_guard(tmp_path):
    ex = object.__new__(SwExecutor)
    ex.saved_path = tmp_path/"part.SLDPRT"
    ex.out_dir = tmp_path
    ex.saved_path.touch()
    with pytest.raises(OpFailed, match="just-saved"):
        ex.op_model_view("top", "*Front", "other.SLDPRT", [10, 10], 1, 0, "", from_saved_part=True)
    ex.op_rebuild_drawing_views = lambda: None
    view = SimpleNamespace(ScaleDecimal=5, GetOutline=lambda: (.090, .074, .160, .134),
                           ReferencedDocument=SimpleNamespace(GetPathName=lambda: str(ex.saved_path)))
    ex.views = {"top": view}
    assert ex.op_verify_turned_views("part.SLDPRT", dict(top=[125, 104]), 5)
    with pytest.raises(OpFailed, match="outline"):
        ex.op_verify_turned_views("part.SLDPRT", dict(top=[124, 104]), 5)
    view.ReferencedDocument.GetPathName = lambda: "wrong.SLDPRT"
    with pytest.raises(OpFailed, match="reference"):
        ex.op_verify_turned_views("part.SLDPRT", dict(top=[125, 104]), 5)


@pytest.mark.parametrize("actual", ["", "技术要求\n允许投产", "技术要求\r\n禁止投产"])
def test_review_note_must_survive_rebuild_before_save(tmp_path, actual):
    from cadmcp.adapters.native import NativeOp

    ex = object.__new__(SwExecutor)
    ex.log, ex.readback, ex.views = [], {}, {"front": object()}
    ex.drawing_technical_notes = lambda: [dict(page=1, text=actual)] if actual else []
    ex._native_view_dimensions = lambda view: []
    saved = []
    ex.op_save_as = lambda **args: saved.append(args)
    result = ex.run([NativeOp("verify_turned_dimensions", dict(targets=[], expected_notes=["技术要求", "禁止投产"])),
                     NativeOp("save_as", dict(name="review", ext=".SLDDRW"))], tmp_path, "review")
    assert bool(saved) == ("禁止投产" in actual)
    assert (result["status"] == "errors") == (not saved)
