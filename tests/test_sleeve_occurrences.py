from hashlib import sha256

import pytest

pytest.importorskip("OCP")

from OCP.BRep import BRep_Builder
from OCP.TopoDS import TopoDS_Compound
from cadmcp.learn.step_pair import _write_step
from cadmcp.learn.channel_export import _solid
from cadmcp.learn.sleeve_occurrences import inspect_occurrences
from cadmcp.learn.step_access import _cylinder
from cadmcp.learn.step_change import _cut_shape


def test_coincident_sleeves_distinguished_from_displaced_copy_without_bom_inference():
    def ring(x):
        def stock(radius):
            return _cylinder((x, 0, 0), (0, 0, 1), radius, 0, 2)
        return _solid(_cut_shape(stock(10), stock(5.5)))

    assembly, builder = TopoDS_Compound(), BRep_Builder()
    builder.MakeCompound(assembly)
    for x in (0, 0, 30):
        builder.Add(assembly, ring(x))
    data = _write_step(assembly)
    result = inspect_occurrences(data, sha256(data).hexdigest(), 0)
    found = result["occurrences"]
    assert result["whole_length_verified"] and found["complete"]
    assert found["coincident_indices"] == [1] and found["other_position_indices"] == [2]
    check, = found["groups"][0]["coincidence_checks"]
    assert check["added_mm3"] == check["removed_mm3"] == 0
    assert found["bom_quantity"] is None and not found["bom_verified"]
