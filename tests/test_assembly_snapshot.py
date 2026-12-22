"""Flat STEP snapshots are matched by placed material, never labels or traversal order."""
import hashlib
import io

import pytest

from cadmcp.learn.assembly_snapshot import match_snapshot
from cadmcp.learn.channel_export import _solid
from cadmcp.learn.step_leaf import _measure
from cadmcp.learn.step_pair import _bounds, _volume

pytest.importorskip("OCP")
from OCP.BRep import BRep_Builder
from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCP.IFSelect import IFSelect_RetDone
from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
from OCP.TopoDS import TopoDS_Compound
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt


def _body(x, hole):
    block = BRepPrimAPI_MakeBox(gp_Pnt(x, 0, 0), 20, 12, 4).Shape()
    axis = gp_Ax2(gp_Pnt(x+hole, 6, -1), gp_Dir(0, 0, 1))
    return _solid(BRepAlgoAPI_Cut(block, BRepPrimAPI_MakeCylinder(axis, 2, 6).Shape()).Shape())


def _step(*bodies):
    # The usual bench exporter itself rejects identical bounds. These cases
    # intentionally contain them, so write a single-root compound directly.
    builder, compound = BRep_Builder(), TopoDS_Compound()
    builder.MakeCompound(compound)
    for body in bodies:
        builder.Add(compound, body)
    writer, raw = STEPControl_Writer(), io.BytesIO()
    assert writer.Transfer(compound, STEPControl_AsIs) == IFSelect_RetDone
    assert writer.WriteStream(raw) == IFSelect_RetDone
    return raw.getvalue()


def test_repeated_body_in_any_order_and_one_based_snapshot_index():
    bodies = {"left": _body(-25, 5), "right": _body(25, 5), "pilot": _body(0, 15)}
    for order in [("pilot", "left", "right"), ("right", "left", "pilot")]:
        raw = _step(*(bodies[name] for name in order))
        result = match_snapshot(raw, bodies)
        assert result["passed"] and result["count"] == 3
        assert result["sha256"] == hashlib.sha256(raw).hexdigest()
        assert set(result["matches"]) == set(bodies)
        assert {r["step_index"] for r in result["matches"].values()} == {1, 2, 3}
        parts = []
        _measure(3, raw, _capture=parts)
        for name, row in result["matches"].items():
            assert row["same_solid"] and row["added_mm3"] == row["removed_mm3"] == 0.
            assert row["bounds_mm"] == _bounds(parts[row["step_index"]-1]) == _bounds(bodies[name])
            assert row["volume_mm3"] == pytest.approx(_volume(bodies[name]))


def test_identical_envelopes_and_volumes_are_only_a_prefilter():
    # Both components occupy the same bounds for this artificial registration.
    # There is still one unique geometric pairing because the bores differ.
    a, b = _body(0, 5), _body(0, 15)
    assert _bounds(a) == _bounds(b) and _volume(a) == pytest.approx(_volume(b))
    result = match_snapshot(_step(b, a), {"a": a, "b": b})
    assert result["count"] == 2
    with pytest.raises(ValueError, match="changed"):
        match_snapshot(_step(a), {"a": b})
    with pytest.raises(ValueError, match="changed"):
        match_snapshot(_step(a, b), {"a": a, "b": a})


def test_same_mass_configuration_exchange_and_sub_mm_displacement_are_rejected():
    placed = {"a": _body(0, 5), "b": _body(25, 15)}
    with pytest.raises(ValueError, match="changed"):
        match_snapshot(_step(_body(0, 15), _body(25, 5)), placed)
    with pytest.raises(ValueError, match="changed"):
        match_snapshot(_step(_body(.0002, 5), placed["b"]), placed)


def test_duplicate_occurrences_are_ambiguous_even_if_the_shapes_match():
    a, b = _body(0, 5), _body(0, 5)
    raw = _step(a, b)
    with pytest.raises(ValueError, match="unique"):
        match_snapshot(raw, {"first": a, "second": b})
    with pytest.raises(ValueError, match="distinct"):
        match_snapshot(raw, {"First": a, "first ": b})


def test_no_missing_or_extra_members_and_limit_before_transfer():
    a, b = _body(0, 5), _body(25, 5)
    with pytest.raises(ValueError, match="count"):
        match_snapshot(_step(a), {"a": a, "b": b})
    with pytest.raises(ValueError, match="count"):
        match_snapshot(_step(a, b), {"a": a})
    with pytest.raises(ValueError, match="64"):
        match_snapshot(b"invalid", {str(i): a for i in range(65)})
    with pytest.raises(ValueError, match="64"):
        match_snapshot(b"", {})


def test_full_sixty_four_piece_snapshot():
    parts = {f"member_{i}": BRepPrimAPI_MakeBox(gp_Pnt(3*i, 0, 0), 1., 1., 1.).Shape() for i in range(64)}
    raw = _step(*reversed(parts.values()))
    assert match_snapshot(raw, parts)["count"] == 64
