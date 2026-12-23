"""Multi-face fitting sweeps and independent local passage checks."""
import asyncio

import pytest

from cadmcp.ir.assembly_resolve import rotate_xyz, translate
from cadmcp.port_order import PortOrder, _gap
from test_guide_travel import box
from test_module_board import _write
from test_port_seat import pair

pytest.importorskip("OCP")


def test_inserted_tip_not_treated_as_the_full_elbow():
    p = dict(axis=0, sign=-1, steps=[(-5, 2), (1, 10)])
    fixed = dict(faces=[([1., 4., 0.], [3., 5., 1.])])
    assert _gap(p, (0, 0, 0), fixed, (0, 0, 0)) == pytest.approx(2)
    assert _gap(p, (0, 0, 0), fixed, (-2, 0, 0)) == 0.
