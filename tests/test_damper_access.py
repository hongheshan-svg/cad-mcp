from types import SimpleNamespace

import pytest

from cadmcp.ir.assembly_resolve import identity, translate
from test_damper_setting import settings


def test_compound_containment_is_not_positive_separation():
    pytest.importorskip("OCP")
    from OCP.BRep import BRep_Builder
    from OCP.TopoDS import TopoDS_Compound
    from cadmcp.learn.translation import _distance
    from test_guide_travel import box

    group = TopoDS_Compound()
    builder = BRep_Builder()
    builder.MakeCompound(group)
    builder.Add(group, box(-8, 0, 0, 3, 3, 3))
    builder.Add(group, box(0, 0, 0, 8, 8, 8))
    small = box(1, 2, 2, 2, 2, 2)
    for first, second in [(group, small), (small, group)]:
        assert _distance(first, second, (0, 0, 0)) == pytest.approx((0, 8))
    assert _distance(small, group, (9, 0, 0)) == pytest.approx((2, 0))
