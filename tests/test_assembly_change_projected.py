"""Assembly registration must retain the checks used for a verified local removal."""
import pytest

pytest.importorskip("OCP")  # 须在导入几何模块之前

from cadmcp.ir.assembly_resolve import identity
from cadmcp.learn.assembly_change import compare
from cadmcp.learn.step_access import _cylinder
from cadmcp.learn.step_change import _solid, _tool
from cadmcp.step_change import MaterialEdit
from test_assembly_change import _request, scene  # noqa: F401
from test_guide_travel import box


def test_reopened_curved_cut_in_installed_member(scene):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut

    blank = _cylinder((0, 0, 0), (1, 0, 0), 7.5, -16, 16)
    edit = MaterialEdit(name="seat", operation="remove", tool=dict(
        shape="cylinder", axis="Z", center_mm=[3.5, 0], diameter_mm=8., span_mm=[-8.5, -6.4]))
    revised = _solid(BRepAlgoAPI_Cut(blank, _tool(edit.tool)).Shape())
    before, raw = scene(("first", blank, "Top/Link-1", "rod", identity()))
    after, data = scene(("second", revised, "Top/Link-1", "rod", identity()))
    request = _request(before, after, targets={"first": dict(edits=[edit])})
    result = compare(request, raw, data)
    row, = result["members"]
    assert result["matched"] and result["compared"] == 1, row
    assert row["changes"] == ["local_geometry"] and row["residual"] is None
    assert row["geometry"]["removed"]["count"] == 1
    assert row["geometry"]["volume_delta_mm3"] == pytest.approx(row["replay"][0]["volume_delta_mm3"], abs=1e-5)


@pytest.mark.parametrize("case", ["declared", "wrong_position", "wrong_identity", "undeclared"])
def test_projected_balance_keeps_local_residual_and_identity_checks(scene, monkeypatch, case):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from cadmcp.learn import step_change

    # Force the same discrepancy independent of the installed OCCT version.
    measure = step_change._volume

    def biased_stock(shape):
        value = measure(shape)
        return value + .0002 if abs(value-1000.) < 1e-7 else value

    monkeypatch.setattr(step_change, "_volume", biased_stock)
    blank = box(0, 0, 0, 10, 10, 10)
    tool = box(7 if case == "wrong_position" else 2, 3, -1, 1, 2, 12)
    actual = _solid(BRepAlgoAPI_Cut(blank, tool).Shape())
    mirror = identity()
    mirror[0] = [-1., 0., 0., 30.]
    before, raw = scene(("a", blank, "Top/Seat-1", "seat", identity()))
    after, data = scene(("b", actual, "Top/Seat-1", "seat", mirror))
    if case == "wrong_identity":
        after["members"]["b"].update(configuration="other", source="spare/Plate")
    edit = dict(name="slot", operation="remove", tool=dict(
        shape="box", lower_mm=[2, 3, -1], upper_mm=[3, 5, 11]))
    target = dict(pose=mirror[:3], edits=[] if case == "undeclared" else [edit])
    result = compare(_request(before, after, targets={"a": target}), raw, data)
    assert result["matched"] == (case == "declared")
    row, = result["members"]
    assert "mirrored" in row["changes"]
    if case == "undeclared":
        assert row["issues"] == ["comparison_failed"]
        return
    assert row["replay"][0]["balance"]["method"] == "common_datum_xyz"
    assert row["geometry"]["balance"]["spread_mm3"] < 1e-5
    if case == "wrong_position":
        assert row["issues"] == ["unexpected_geometry"]
        for side in ("added", "removed"):
            assert row["residual"][side]["volume_mm3"] == pytest.approx(20.)
    elif case == "wrong_identity":
        assert set(row["issues"]) == {"configuration_changed", "source_changed"}
