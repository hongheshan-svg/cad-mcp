"""D011 distinguishes planning from a requested but incomplete table read."""
import pytest

from cadmcp.detailing import DrawingPlan, check_bom_association, check_drawing


@pytest.fixture
def plan():
    return DrawingPlan(model="Station", model_kind="assembly", sheet="A2", sheet_size=(594, 420),
                       scale=1, projection="first_angle", views=[], dims=[], notes=[], title_block={},
                       bom=[dict(item=1, part_no="BED", qty=1), dict(item=2, part_no="PAD", qty=2)])


def _errors(plan, rendered):
    return [r for r in check_drawing(plan, rendered) if r["rule"] == "D011" and r["severity"] == "error"]


def test_planning_and_disabled_bom_do_not_require_readback(plan):
    assert not _errors(plan, None)
    assert check_bom_association(plan, None) == []
    assert _errors(plan, {})
    assert _errors(plan, {"balloon_items": [1, 2]})
    plan.bom = []
    assert not _errors(plan, {})


def test_native_integer_formats_and_reverse_order_are_valid(plan):
    assert not _errors(plan, {"bom_rows": [(" 02 ", "PAD", "2.000"), [1, "BED", 1.0]]})


def test_unsupported_static_tables_are_explicitly_unverified(plan):
    static = {"bom_readback": "unsupported"}
    finding, = check_bom_association(plan, static)
    assert finding["rule"] == "D011" and finding["severity"] == "warning"
    assert _errors(plan, {**static, "bom_rows": []})
    assert _errors(plan, {**static, "native_bom": None})


@pytest.mark.parametrize("value", [
    1.9, "1.9", "1.00000000000000001", "1e0", "NaN", float("nan"), float("inf"),
    True, False, None, {}, [], "", "0", "-1",
])
@pytest.mark.parametrize("column", [0, 2])
def test_no_fractional_items_or_quantities_and_no_numeric_coercion(plan, column, value):
    rows = [[1, "BED", 1], [2, "PAD", 2]]
    rows[0][column] = value
    assert _errors(plan, {"bom_rows": rows})


@pytest.mark.parametrize("rows", [
    None, {}, [], "1 BED 1", [None], [123], [[]], [["1", "BED"]], [(1, "BED", 1, 0)],
    [(1, ["BED"], 1), (2, "PAD", 2)], [(1, "BED", 1)], [(1, "BED", 1), (2, "PAD", 3)],
    [(1, "BED", 1), (2, "PAD", 2), ("01", "BED", "1.00")],
    [(1, "BED", 1), ("01", "PAD", 2)], [(1, "PAD", 2), (2, "BED", 1)],
])
def test_missing_malformed_repeated_and_swapped_rows_are_errors(plan, rows):
    assert _errors(plan, {"bom_rows": rows})


def test_verified_repeat_region_can_number_its_rows_independently(plan):
    native = dict(table_id=17, assembly="station", rows=[
        dict(item=1, part_no="PAD", qty=2), dict(item=2, part_no="BED", qty=1)])
    assert not _errors(plan, {"native_bom": native})
    assert _errors(plan, {"bom_rows": [], "native_bom": native})
    assert _errors(plan, {"native_bom": dict(native, assembly="Other")})
    assert _errors(plan, {"native_bom": dict(native, rows=[])})
    assert _errors(plan, {"native_bom": dict(native, rows=native["rows"]+[dict(item=3, part_no="BED", qty=1)])})
    native["rows"][1]["item"] = 1
    assert _errors(plan, {"native_bom": native})
