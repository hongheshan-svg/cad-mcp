"""Registered precision recovery must preserve the new cuts and unrelated solids."""
import re

import pytest

from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn import access_step as access
from cadmcp.learn.channel_export import _solid
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_change import _cut_shape, _difference
from cadmcp.learn.step_leaf import _measure
from cadmcp.learn.step_pair import _mounted, _volume, _write_step
from cadmcp.learn.step_shoulders import _parse

pytest.importorskip("OCP")
from OCP.BRep import BRep_Builder
from OCP.TopoDS import TopoDS_Compound
from cadmcp.learn.step_access import _cylinder


def compound(*bodies):
    builder = BRep_Builder()
    combo = TopoDS_Compound()
    builder.MakeCompound(combo)
    for body in bodies:
        builder.Add(combo, body)
    return _write_step(combo)


def altered(data, value=b"2.5E-2"):
    data, n = re.subn(rb"UNCERTAINTY_MEASURE_WITH_UNIT\s*\(\s*LENGTH_MEASURE\([^)]+\)",
                      b"UNCERTAINTY_MEASURE_WITH_UNIT(LENGTH_MEASURE("+value+b")", data, count=1)
    assert n == 1
    return data


def precisions(data):
    rows, solids = _parse(data)
    return [access._precision(rows, solid)[-1] for solid in solids]


@pytest.fixture(scope="module")
def stock():
    before = _box(-40, 40, -20, 20, -5, 5)
    source = altered(_write_step(before)).replace(b"distance_accuracy_value", b"PRIVATE_LABEL")
    centers = [(-20., -7.), (15., 8.)]
    target = before
    for x, y in centers:
        target = _solid(_cut_shape(target, _cylinder((x, y, 0), (0, 0, 1), 6., -6., 6.)))
    return source, before, target, centers


def test_first_component_only_preserves_different_placement_and_cuts(stock):
    source, _, target, _ = stock
    placed = _mounted(target, translate(1., 3., 5.)[:3], copy=False)
    second = _box(45, 49, 6, 9, 0, 3)
    original = compound(placed, second)
    modified = access.restore_first_precision(source, original)
    assert precisions(modified) == [b"2.5E-2", precisions(original)[1]]
    assert b"PRIVATE_LABEL" not in modified
    out = []
    _measure(2, modified, _capture=out)
    plate, other = sorted(out, key=_volume, reverse=True)
    assert _difference(placed, plate)["same_solid"] and _difference(second, other)["same_solid"]


def test_ambiguous_source_or_units_are_rejected(stock):
    source, before, target, _ = stock
    data = _write_step(target)
    for bad in (compound(before, target), altered(source, b"-1."), source.replace(b".MILLI.", b".CENTI.")):
        with pytest.raises(ValueError):
            access.restore_first_precision(bad, data)
    repeated = _mounted(target, translate(100., 0., 0.)[:3], copy=False)
    with pytest.raises(ValueError, match="shared first"):
        access.restore_first_precision(source, compound(target, repeated))
