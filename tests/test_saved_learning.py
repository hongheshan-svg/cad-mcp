import pytest

from cadmcp.learn.saved_learning import SavedLearning, SavedObservation, plan_saved


OLD = "Sketch1\t\t83.512\t: D2\t8 - 8, D3\t3.5 - 3.5, D1\t12 - 12"
NEW = "Sketch1\t\t8123.5\t: D2\t8 - 8, D1\t12 - 12, D3\t3.5 - 3.5"


def saved(name, sketch=OLD, **changes):
    fields = {"configurations": "main", "sketch_text": sketch, "material": "steel"}
    defaults = dict(source=name, file_sha256=name*64, kind="part", material="steel",
                    properties={"title": "finger"}, text_fields=fields, truncated_fields=[])
    return SavedObservation(**(defaults | changes))


def compare(a, b):
    return plan_saved(SavedLearning(completed=[a], candidates=[b]))


def test_parameter_order_only_and_independent_property():
    r = compare(saved("a"), saved("b", NEW))
    assert r["counts"]["reuse"] == 5 and not r["study_batches"]
    assert r["captures"][0]["order_only"] == ["text/sketch_text"]
    assert not r["interchangeable"] and not r["geometry_verified"] and r["native_files_checked"] == 0
    assert r["design_checks_required"] and not r["production_release"]
    r = compare(saved("a"), saved("b", NEW, properties={"title": "jaw"}))
    assert r["captures"][0]["changed"] == ["property/title"]
    assert [x["item"] for x in r["items"] if x["action"] == "study"] == ["property/title", "inventory"]


@pytest.mark.parametrize("changed", [
    NEW.replace("8123.5", "8133.5").replace("12 - 12", "13 - 13"),
    NEW.replace("D1", "D2"), NEW.replace("D1", "D4"),
    NEW.replace("12 - 12", "12 - 13"), NEW.replace("8123.5", "83.512"),
    NEW.replace("Sketch1", "Sketch2"), NEW+"\n"+NEW, NEW.replace("12", "12°"),
    NEW.replace("Sketch1", "Sketch1\tother"),
    NEW.replace("8123.5", "123.58").replace("8 - 8, D1\t12 - 12, D3\t3.5 - 3.5",
                                          "12 - 12, D1\t3.5 - 3.5, D3\t8 - 8"),
])
def test_do_not_hide_new_dimension_reassignment_bad_prefix_or_duplicate(changed):
    diff = compare(saved("a"), saved("b", changed))["captures"][0]
    assert diff["changed"] == ["text/sketch_text"] and not diff["order_only"]


def test_component_order_quantity_and_missing_properties():
    def asm(name, rows):
        return saved(name, kind="assembly", text_fields=dict(configurations="main", component_text=rows))

    a = asm("a", "axis-1\nfinger-1\nfinger-1")
    b = asm("b", "finger-1\nfinger-1\naxis-1")
    assert not compare(a, b)["study_batches"]
    c = asm("c", "axis-1\nfinger-1\nstop-1")
    diff = compare(a, c)["captures"][0]
    assert diff["component_rows"] == dict(added={"stop-1": 1}, removed={"finger-1": 1})
    c.properties.clear()
    assert compare(a, c)["captures"][0]["removed"] == ["property/title"]


def test_truncated_missing_configuration_and_inconsistent_file_not_reused():
    a = saved("a")
    b = saved("b", NEW, truncated_fields=["sketch_text"])
    diff = compare(a, b)
    assert diff["counts"]["verify_input"] == 2 and diff["captures"][0]["order_only"] == []
    b.truncated_fields.clear()
    b.text_fields.pop("configurations")
    assert compare(a, b)["counts"]["verify_input"] == 4
    assert compare(a, saved("b", truncated_fields=["document_text"]))["counts"]["verify_input"] == 2
    with pytest.raises(ValueError, match="same file digest"):
        compare(a, saved("a", NEW))


def test_multiple_explicit_comparisons_route_only_delta_tasks():
    a = saved("a", OLD + "\nSketch2\t\t3\t: D1\t3 - 3\nSketch3\t\t")
    b = saved("b", "Sketch4\t\t")
    c = saved("c", NEW + "\nSketch2\t\t4\t: D1\t4 - 4\nSketch5\t\t")
    d = saved("d", "Sketch4\t\t\nSketch6\t\t")
    req = SavedLearning(completed=[a, b], candidates=[c, d])
    assert all("baseline" not in t for t in plan_saved(req)["captures"])
    req.compare_to = {"c": "a", "d": "b"}
    result = plan_saved(req)
    x, y = result["captures"]
    assert x["baseline"] == {"source": "a", "file_sha256": "a"*64}
    delta = x["field_deltas"]["text/sketch_text"]
    assert delta["unchanged"] == 1 and not delta["order_changed"]
    assert delta["added"] == {"Sketch5": "Sketch5\t\t"}
    assert delta["removed"] == {"Sketch3": "Sketch3\t\t"}
    assert delta["changed"] == {"Sketch2": {"parameters": {"D1": {"before": "3", "after": "4"}},
                                           "display_precision": {}}}
    assert not y["field_deltas"]["text/sketch_text"]["changed"]
    assert [r["delta_from"] for batch in result["study_batches"] for r in batch
            if r["item"] == "text/sketch_text"] == ["a", "b"]
    assert not result["geometry_verified"] and result["design_checks_required"]


@pytest.mark.parametrize("links", [{"c": "d"}, {"b": "d"}, {"b": "c"}])
def test_reject_unavailable_or_wrong_kind_baseline(links):
    with pytest.raises(ValueError, match="compare_to"):
        plan_saved(SavedLearning(completed=[saved("a"), saved("c", kind="assembly")],
                                 candidates=[saved("b")], compare_to=links))


def test_precision_is_still_checked_and_units_reassignment_and_missing_values_survive():
    a = saved("a", "S\t\t<MOD-DIAM>827°\t: D1\t<MOD-DIAM>8 - <MOD-DIAM>8, D2\t2 - 2, D3\t7° - 7°")
    b = saved("b", "S\t\t7<MOD-DIAM>8.003\t: D3\t7 - 7, D1\t<MOD-DIAM>8.00 - <MOD-DIAM>8.00, D4\t3 - 3")
    result = compare(a, b)
    changes = result["captures"][0]["field_deltas"]["text/sketch_text"]["changed"]["S"]
    assert changes["display_precision"] == {"D1": {"before": "<MOD-DIAM>8", "after": "<MOD-DIAM>8.00"}}
    assert changes["parameters"] == {"D2": {"before": "2", "after": None},
                                     "D3": {"before": "7°", "after": "7"},
                                     "D4": {"before": None, "after": "3"}}
    assert result["counts"]["study"] == 2


def test_ambiguous_truncated_and_cross_configuration_never_narrow_review():
    for b in (saved("b", NEW + "\n" + NEW), saved("b", NEW + "\n"),
              saved("b", "S", truncated_fields=["feature_text"]),
              saved("b", text_fields={"sketch_text": "S", "configurations": "other"})):
        r = compare(saved("a"), b)
        assert not r["captures"][0]["field_deltas"]
        assert not any("delta_from" in item for batch in r["study_batches"] for item in batch)
    x = compare(saved("a"), saved("b", NEW.replace("12 - 12", "12 - 14")))
    assert x["captures"][0]["field_deltas"]["text/sketch_text"]["changed"]["Sketch1"]["review"] == "raw_row"


def test_embedded_sections_use_original_line_numbers_and_preserve_uncovered_edits():
    def create(key, sketch, extra, fillet):
        t = "Sketch:\n" + sketch + extra + "\nFeature:\n" + fillet
        return saved(key, text_fields=dict(configurations="one", sketch_text=sketch, feature_text=t))

    a = create("a", "A\nB", "", "R0.3")
    b = create("b", "B\nA\nC", "", "R0.2")
    changes = compare(a, b)["captures"][0]["field_deltas"]
    assert changes["text/sketch_text"]["order_changed"]
    assert changes["text/feature_text"] == dict(covered_by=["text/sketch_text"],
                                               remaining_rows=[dict(before=[5], after=[6])])
    for extra in ("\nUnexpected", "\nSketch:", "other", "\nFeature:\nExtra"):
        c = create("c", "B\nA\nC", extra, "R0.2")
        f = compare(a, c)["captures"][0]["field_deltas"].get("text/feature_text")
        assert not f or f["remaining_rows"]


def test_repeated_assembly_rows_and_trailing_tabs_not_lost():
    def create(key, rows):
        t = "Reference:\n" + rows + "\t\nSketch:\nOrigin"
        return saved(key, kind="assembly", text_fields=dict(configurations="one", component_text=rows,
                                                            feature_text=t))
    a = create("a", "axis\naxis")
    b = create("b", "axis\nstop")
    d = compare(a, b)["captures"][0]["field_deltas"]
    assert d["text/component_text"] == dict(added={"stop": 1}, removed={"axis": 1})
    assert d["text/feature_text"] == dict(remaining_rows=[], covered_by=["text/component_text"])
    b.text_fields["feature_text"] = b.text_fields["feature_text"].replace("stop\t", "stop")
    assert compare(a, b)["captures"][0]["field_deltas"]["text/feature_text"]["remaining_rows"]
