"""Common-tool screening must retain pickup pose and placement allowances."""
import pytest
from pydantic import ValidationError

from cadmcp.jaw_family import CommonJaw, JawFamily, _covers, compare_jaws
from cadmcp.ir import DrawingSpec
from cadmcp.jaw_fit import _trial_sheet
from test_jaw_fit import drive
from test_jaw_land import ribbed, setup
from test_jaw_pickup import box, study


def options():
    return dict(common=CommonJaw(**study(("a", "b")).model_dump()), axial_error_mm=.05, side_error_mm=.25,
                alternatives=[dict(products=["a"], part_no="One", assembly_no="One-set"),
                              dict(products=["b"], part_no="Two", assembly_no="Two-set",
                                   land=setup().pickup.land)])


def test_external_width_does_not_prove_contact(drive):
    b = ribbed()["case"]
    result = compare_jaws(JawFamily(**options()), drive, dict(a=box(y=-12.5, width=25), b=b))
    shared, flat, raised = result["groups"]
    assert shared["support"]["b"]["nominal_mm2"] == pytest.approx([8, 8])
    assert shared["status"] == "held" and "contact_allowance" in shared["issues"]
    assert flat["support"]["a"]["lower_mm2"] == pytest.approx([24, 24], abs=1e-5)
    assert raised["support"]["b"]["lower_mm2"] == [15, 15]
    assert result["partitions"] == [["One", "Two"]]
    assert set(result["trials"]) == {"One", "Two"}
    assert result["trials"]["Two"]["trial"]["drawing"]["title_block"]["designer"] == "AI"
    assert not result["motion_authorized"] and not result["production_release"]
    assert not result["selection_review"]["preferred"] and not result["purchase_authorized"]


def test_offset_product_clips_guaranteed_flat_contact(drive):
    args = options()
    args["alternatives"].pop()
    args["common"].pickup.products["a"].min_area_mm2 = 23.5
    result = compare_jaws(JawFamily(**args), drive, dict(a=box(z=-6), b=box()))
    group = result["groups"][0]
    row = group["support"]["a"]
    assert row["nominal_mm2"] == pytest.approx([24, 24])
    assert row["lower_mm2"] == pytest.approx([23, 23], abs=1e-5)
    assert group["issues"] == ["contact_allowance"]
    assert not result["partitions"] and not result["trials"]


def test_failed_land_does_not_suppress_a_valid_shared_option(drive):
    result = compare_jaws(JawFamily(**options()), drive, dict(a=box(), b=box()))
    assert result["groups"][-1]["status"] == "unresolved"
    assert result["partitions"] == [["Test-1"]]


def test_keep_all_exact_covers_without_overlapping_product_assignments():
    def candidate(name, keys):
        return dict(status="trial_candidate", part_no=name, products=list(keys))
    items = [candidate(n, n) for n in ("abc", "ab", "bc", "a", "b", "c")]
    assert _covers(items, list("abc")) == [["abc"], ["ab", "c"], ["bc", "a"], ["a", "b", "c"]]


def test_scale_uses_whole_assembly_and_keeps_bom_lane_clear():
    sheet = DrawingSpec(model="Trial", sheet="A2", sections="none", bom_table=True,
                        views=[dict(type=v) for v in ("front", "top", "left", "iso")])
    small = [((-35, -15, -8), (40, 15, 8))]
    assert _trial_sheet(sheet, small).scale == 2
    for start in (-110, -630):
        assert _trial_sheet(sheet, small + [((start, -3, -3), (-30, 3, 3))]).scale == "auto"
    assert sheet.scale == "auto"


@pytest.mark.parametrize("field,value", [
    ("products", ["a", "a"]), ("products", ["a", "other"]), ("products", ["b", "a"]),
    ("assembly_no", "TEST-1"), ("part_no", "TWO"),
])
def test_group_validation(field, value):
    args = options()
    args["alternatives"][0][field] = value
    with pytest.raises(ValidationError):
        JawFamily(**args)


def test_land_cannot_silently_reduce_position_uncertainty():
    args = options()
    args["side_error_mm"] = .5
    with pytest.raises(ValidationError, match="allowances"):
        JawFamily(**args)
    args = options()
    args["alternatives"][1]["products"] = ["a", "b"]
    with pytest.raises(ValidationError, match="one product"):
        JawFamily(**args)
