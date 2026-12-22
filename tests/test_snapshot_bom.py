"""Exercise the saved-occurrence contract with the native table and balloon formats."""
from dataclasses import replace
from pathlib import Path

import pytest

from cadmcp.native_bom import DrawingBomRow, bind_drawing_balloons
from cadmcp.snapshot_bom import verify_drawing


@pytest.fixture
def drawing():
    tmp_path = Path("/sample-workspace")
    expected = [
        dict(item=1, source="file:Plate.SLDPRT", part_no="P01", title="试板", material="45#",
             instances=["foot"], qty=1),
        dict(item=2, source="file:Pin.SLDPRT", part_no="P02", title="圆柱销", material="GCr15",
             instances=["pin1", "pin2"], qty=2),
    ]
    occurrences = dict(foot="Plate-1", pin1="Pin-7", pin2="Pin-11")
    # Deliberately reverse table and member order. Numbering remains that of the final drawing plan.
    rows = [DrawingBomRow(2, "P02", 2, tmp_path/"Pin.sldprt", "Main", ("Pin-11", "Pin-7"), "圆柱销", "GCr15"),
            DrawingBomRow(1, "P01", 1, tmp_path/"Plate.SLDPRT", "默认", ("Plate-1",), "试板", "45#")]
    targets = [dict(item="2", occurrences=["Pin-11"], view="工程图视图1"),
               dict(item="1", occurrences=["Plate-1"], view="工程图视图1")]
    rows = bind_drawing_balloons(rows, targets)
    versions = {k: dict(sha256=("a" if k == "foot" else "b")*64,
                        configuration="默认" if k == "foot" else "Main") for k in occurrences}
    leaders = [dict(item=2, instance="pin2", part_no="P02", pos=(0, 10), anchor=(10, 20), side="left"),
               dict(item=1, instance="foot", part_no="P01", pos=(0, 20), anchor=(10, 10), side="left")]
    return rows, expected, occurrences, dict(versions=versions, balloons=leaders, workspace=tmp_path)


def test_native_row_order_is_independent_and_exact_balloon_target_is_preserved(drawing):
    rows, expected, occurrences, options = drawing
    result = verify_drawing(rows, expected, occurrences, **options)
    assert result["passed"] and result["row_count"] == 2 and result["instance_count"] == 3
    assert result["balloon_count"] == 2 and result["planned_targets_checked"] and result["workspace_checked"]
    assert result["configurations_checked"] and str(options["workspace"]) not in str(result)
    pins = result["rows"][1]
    assert pins["instances"] == ["pin1", "pin2"] and pins["occurrences"] == ["Pin-7", "Pin-11"]
    assert pins["balloon_targets"] == [dict(view="工程图视图1", instance="pin2", occurrences=["Pin-11"])]
    assert result == verify_drawing(rows[::-1], expected[::-1], occurrences, **options)
    partial = verify_drawing(rows, expected, occurrences)
    assert not partial["planned_targets_checked"] and not partial["configurations_checked"]


@pytest.mark.parametrize("changes", [
    dict(qty=1), dict(part_no="P02A"), dict(item=1), dict(item=3), dict(material=None),
    dict(title="圆锥销"), dict(configuration="Other"), dict(displayed_label="P02 Other"),
    dict(occurrences=None), dict(occurrences=("Pin-7", "Pin-7")), dict(occurrences=("Pin-7", "Pin-1")),
    dict(balloon_targets=()), dict(balloon_targets=(("front", ()),)), dict(balloon_targets=(("", ("Pin-11",)),)),
    dict(balloon_targets=(("front", ("Pin-7",)),)), dict(balloon_targets=(("front", ("Pin-11/Child-1",)),)),
    dict(balloon_targets=(("front", ("Plate-1",)),)), dict(balloon_targets=(("front", ("Pin-11", "Pin-7")),)),
    dict(balloon_targets=(("front", ("Pin-11",)), ("side", ("Pin-11",)))),
])
def test_wrong_or_ambiguous_display_membership_and_leaders_fail(drawing, changes):
    rows, expected, occurrences, options = drawing
    rows[0] = replace(rows[0], **changes)
    with pytest.raises(ValueError):
        verify_drawing(rows, expected, occurrences, **options)


@pytest.mark.parametrize("fault", ["absent", "extra", "mapping", "same", "state", "folder", "other", "hash",
                                   "missing_version", "leader", "ambiguous_plan", "foreign_target"])
def test_state_and_version_inventory_are_exact(drawing, fault):
    rows, expected, occurrences, options = drawing
    if fault == "absent":
        rows.pop()
    elif fault == "extra":
        rows.append(replace(rows[0], item=3))
    elif fault == "mapping":
        del occurrences["pin1"]
    elif fault == "same":
        occurrences["pin2"] = "PIN-7"
    elif fault == "state":
        occurrences["removed"] = "Screw-8"
    elif fault == "folder":
        rows[0] = replace(rows[0], file=options["workspace"]/"other"/"Pin.SLDPRT")
    elif fault == "other":
        rows[0] = replace(rows[0], file=options["workspace"]/"Pin2.SLDPRT")
    elif fault == "hash":
        options["versions"]["pin2"]["sha256"] = "a"*64
    elif fault == "missing_version":
        del options["versions"]["foot"]
    elif fault == "leader":
        options["balloons"].pop()
    elif fault == "ambiguous_plan":
        expected[0]["instances"] = ["pin1"]
    elif fault == "foreign_target":
        options["balloons"][0]["instance"] = "foot"
    with pytest.raises(ValueError):
        verify_drawing(rows, expected, occurrences, **options)


def test_default_membership_cannot_accept_another_rows_leader(drawing):
    rows, expected, occurrences, _ = drawing
    rows[0] = replace(rows[0], balloon_targets=(("side", ("Plate-1",)),))
    with pytest.raises(ValueError, match="balloon"):
        verify_drawing(rows, expected, occurrences)


def test_standard_display_matches_native_compiler_and_windows_path_spelling(drawing):
    rows, expected, occurrences, _ = drawing
    expected[1].update(standard="GB/T 70.1", properties={"等级": "8.8"})
    rows[0] = replace(rows[0], part_no="GB/T 70.1", material="8.8级", file=Path(r"D:\Job\PIN.sldprt"))
    rows[1] = replace(rows[1], file=Path(r"D:\Job\PLATE.SLDPRT"))
    result = verify_drawing(rows, expected, occurrences, workspace="d:/job")
    assert result["rows"][1]["part_no"] == "GB/T 70.1"
