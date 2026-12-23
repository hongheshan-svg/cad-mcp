import math
from itertools import product

import pytest

from cadmcp.ir.assembly_resolve import translate


def test_false_containment_rechecked_only_for_disjoint_boxes(monkeypatch):
    pytest.importorskip("OCP")
    from OCP import BRepExtrema
    from OCP.TopAbs import TopAbs_SOLID
    from cadmcp.learn.translation import _gap
    from test_guide_travel import box

    actual = BRepExtrema.BRepExtrema_DistShapeShape

    def distance(a, b):
        result = actual(a, b)
        if a.ShapeType() == TopAbs_SOLID:
            return type("FalseInside", (), dict(IsDone=result.IsDone, NbSolution=result.NbSolution,
                                                Value=lambda self: 0., InnerSolution=lambda self: True))()
        return result

    monkeypatch.setattr(BRepExtrema, "BRepExtrema_DistShapeShape", distance)
    outer = box(0, 0, 0, 10, 10, 10)
    assert _gap(outer, box(1, 1, 1, 1, 1, 1)) == 0.
    assert _gap(outer, box(26, 1, 1, 1, 1, 1)) == pytest.approx(16.)
