import pytest

from cadmcp.design_review import design_review
from cadmcp.drawing_review import _comparison_html
from cadmcp.review_comparison import compare_assembly_interferences


def hit(x, volume=2., **fields):
    return {"components": ["Part/Body-1", "Part/Cap-1"], "volume_mm3": volume,
            "location": {"centroid_mm": [x, 0, 0], "body_box_mm": [x-1, -1, -1, x+1, 1, 1]}, **fields}


def report(*rows, config="上盖", **patch):
    measured = dict(ok=True, status="verified", method="exact", count=len(rows), interferences=list(rows))
    return {"assemblies": [{"name": "<Seal>", "file": "Seal.SLDASM", "interference": {**measured, **patch},
                            "boms": [dict(status="verified", source="cad", configuration=config)]}]}


def delta(before, after):
    row, = compare_assembly_interferences(before, after, str.casefold)
    return row


def test_independent_regions_are_order_insensitive_with_multiplicity():
    before = report(hit(0), hit(5), hit(5))
    after = report(hit(5), hit(5, 2.00000001), hit(0, components=["Part/Cap-1", "Part/Body-1"]))
    row = delta(before, after)
    assert row["status"] == "matched" and row["matched_count"] == 3
    assert row["before_only"] == row["after_only"] == []
    changed = delta(before, report(hit(0), hit(10), hit(5)))
    assert changed["status"] == "changed" and changed["matched_count"] == 2
    assert changed["before_only"][0]["centroid_mm"] == [5, 0, 0]
    assert changed["after_only"][0]["centroid_mm"] == [10, 0, 0]
    assert delta(before, report(hit(0)))["before_only"][0]["count"] == 2
    assert delta(report(), report())["matched_count"] == 0


def test_volume_redistribution_and_extent_change_do_not_cancel():
    changed = delta(report(hit(0, 1), hit(10, 3)), report(hit(0, 2), hit(10, 2)))
    assert changed["status"] == "changed" and changed["matched_count"] == 0
    new = hit(1)
    new["location"]["body_box_mm"][0] -= .25
    assert delta(report(hit(1)), report(new))["status"] == "changed"


def test_paths_stay_with_their_own_instance_and_html_escapes_component_names():
    before = report(hit(0, component_paths=[[2], [1]]))
    swapped = report(hit(0, component_paths=[[1], [2]], components=["Part/Cap-1", "Part/Body-1"]))
    assert delta(before, swapped)["status"] == "matched"
    after = report(hit(0, component_paths=[[3], [1]], components=["<i>", "Part/Cap-1"]))
    comparison = {"baseline": "baseline/review.json", "drawings": [],
                  "assembly_interferences": [delta(before, after)]}
    html = _comparison_html(comparison, lambda rows, *_: "".join(rows))
    assert "仅改前 1 处，仅改后 1 处" in html and "&lt;i&gt;" in html and "&lt;Seal&gt;" in html
    assert any("仅改后 1 处" in line for line in design_review({"comparison": comparison})[0]["evidence"])


@pytest.mark.parametrize("questionable", [
    report(hit(0), status="incomplete"), report(hit(0), method="aabb"), report(hit(0), count=2),
    report(hit(0), unconfirmed_interferences=[{}]), report(hit(0), partial_occurrence_paths=True),
    report(hit(0, location={})), report(hit(0, float("nan"))), report(hit(0, component_paths=[[1], [1]])),
    report(hit(0, components=["same", "same"])),
    report(None), report(hit(0, location="unknown")), report(hit(0), ok="false"),
    report(hit(0), file="Other.SLDASM"),
])
def test_partial_or_ambiguous_inputs_are_not_equal(questionable):
    assert delta(questionable, questionable)["status"] == "unavailable"


def test_scope_and_configuration_remain_distinct_from_zero_hits():
    assert delta({}, report())["status"] == "outside_scope"
    assert delta(report(), report(config="下盖"))["status"] == "configuration_changed"
    assert delta(report(config=None), report())["status"] == "configuration_unverified"
    repeated = report()
    repeated["assemblies"] *= 2
    with pytest.raises(ValueError, match="duplicate assembly"):
        delta(repeated, report())
