"""Pure parameter propagation. No registered CAD session is needed."""

from copy import deepcopy

import pytest
from pydantic import ValidationError

from cadmcp.errors import SPEC_INVALID, CadError
from cadmcp.parameter_links import ParameterLink, ParameterRef, expand_updates


def _ref(model, parameter):
    return {"model": model, "parameter": parameter}


def _fixture():
    parameters = {
        "Seat": {"Floor": 4, "Stock": 14, "Depth": "Stock - Floor", "Width": 25},
        "Assembly": {"Depth": 10, "Lift": .2, "Required": "Depth + Lift"},
        "Seal": {"Length": 10.2, "Radius": 5},
        "Guide": {"Width": 24},
        "Unrelated": {"Invalid": "unknown("},
    }
    # Declare the chain in reverse order. The local Assembly.Required
    # expression is the only connection between the two links.
    links = [
        ParameterLink(target=_ref("Seal", "Length"), inputs={"h": _ref("Assembly", "Required")}, expression="h"),
        ParameterLink(target=_ref("Assembly", "Depth"), inputs={"d": _ref("Seat", "Depth")}, expression="d"),
        ParameterLink(target=_ref("Guide", "Width"), inputs={"w": _ref("Seat", "Width")}, expression="w-1"),
    ]
    return parameters, links


def _invalid(params, updates, links, match=None):
    original = deepcopy((params, updates, links))
    with pytest.raises(CadError, match=match) as exc:
        expand_updates(params, updates, links)
    assert exc.value.code == SPEC_INVALID
    assert original == (params, updates, links)


def test_local_and_cross_model_dependencies_in_one_order():
    params, links = _fixture()
    updates = {"Seat": {"Stock": 15}, "Assembly": {"Lift": .4}}
    original = deepcopy((params, updates, links))
    expanded, changes = expand_updates(params, updates, links)
    assert expanded == {"Seat": {"Stock": 15}, "Assembly": {"Lift": .4, "Depth": 11}, "Seal": {"Length": 11.4}}
    assert changes == [
        {**links[1].model_dump(), "old": 10, "new": 11},
        {**links[0].model_dump(), "old": 10.2, "new": 11.4},
    ]
    expanded["Seat"]["Stock"] = 42
    changes[0]["inputs"]["d"]["model"] = "Altered"
    assert original == (params, updates, links)


def test_branch_isolation_and_validation_only():
    params, links = _fixture()
    assert expand_updates(params, {}, links) == ({}, [])
    # An untouched branch may differ at floating point round-off scale.
    params["Guide"]["Width"] += 1e-11
    expanded, changes = expand_updates(params, {"Assembly": {"Lift": .5}}, links)
    assert expanded == {"Assembly": {"Lift": .5}, "Seal": {"Length": 10.5}}
    assert changes == [{**links[0].model_dump(), "old": 10.2, "new": 10.5}]
    assert expand_updates(params, {"Seal": {"Radius": 5.1}}, links) == ({"Seal": {"Radius": 5.1}}, [])
    params["Guide"]["Width"] = 23
    _invalid(params, {}, links, "Guide.Width")
    _invalid(params, {"Seat": {"Stock": 15}}, links, "Guide.Width")
    _invalid(params, {"Seat": {"Width": 24}}, links, "Guide.Width")


def test_changed_local_expression_and_multiple_aliases():
    params, links = _fixture()
    links[0] = ParameterLink(target=_ref("Seal", "Length"), expression="max(minimum, length) + extra",
                             inputs={"minimum": _ref("Seat", "Floor"), "length": _ref("Assembly", "Depth"),
                                     "extra": _ref("Assembly", "Lift")})
    expanded, changes = expand_updates(params, {"Seat": {"Depth": "Stock/2 + Floor"}}, links)
    assert expanded == {"Seat": {"Depth": "Stock/2 + Floor"}, "Assembly": {"Depth": 11}, "Seal": {"Length": 11.2}}
    assert changes[1]["inputs"] == links[0].model_dump()["inputs"]


def test_unchanged_result_is_audited_without_rewriting_target():
    params, links = _fixture()
    edits = {"Seat": {"Stock": 16, "Floor": 6}}
    expanded, changes = expand_updates(params, edits, links)
    assert expanded == edits
    assert [r["target"]["model"] for r in changes] == ["Assembly", "Seal"]
    assert all(r["new"] == r["old"] for r in changes)


def test_local_and_cross_model_cycles_in_original_or_proposal():
    params, links = _fixture()
    cycle = ParameterLink(target=_ref("Seat", "Stock"), expression="h + 3.8",
                          inputs={"h": _ref("Seal", "Length")})
    _invalid(params, {}, [*links, cycle], "circular")
    _invalid(params, {"Assembly": {"Lift": "Required/10"}}, links, "circular")
    # This new local formula closes a cycle through a cross-model link.
    back = ParameterLink(target=_ref("Seat", "Width"), expression="x + 14.8",
                         inputs={"x": _ref("Seal", "Length")})
    _invalid(params, {"Seat": {"Stock": "Width-11"}}, [*links, back], "circular")
    params["Seat"]["Stock"] = "Depth + Floor"
    _invalid(params, {"Seat": {"Stock": 15}}, links, "circular")


def test_no_implicit_second_driver_or_formula_overwrite():
    params, links = _fixture()
    _invalid(params, {}, links + links[:1], "multiple drivers")
    _invalid(params, {"Assembly": {"Depth": 10}}, links, "directly edit")
    _invalid(params, {"Seat": {"Stock": 15}, "Seal": {"Length": 11.2}}, links, "directly edit")
    params["Seal"]["Length"] = "2*Radius + 0.2"
    _invalid(params, {}, links, "local expression")


@pytest.mark.parametrize("bad", [True, None, [], {}, 1j, float("nan"), float("inf"), "sqrt(-1)",
                                 "1/0", "1e309", "missing + 1", "(-1)**0.5", "sin()", "2**5000", "1 + "])
def test_illegal_numeric_values_and_formula_failures_are_spec_errors(bad):
    params, links = _fixture()
    _invalid(params, {"Seat": {"Stock": bad}}, links)
    params["Seat"]["Stock"] = bad
    _invalid(params, {}, links)


def test_bad_inputs_and_expression_names():
    params, links = _fixture()
    _invalid(params, {"Unknown": {"Stock": 14}}, links)
    _invalid(params, {"Seat": {"Unlisted": 15}}, links)
    _invalid(params, {"Seat": {}}, links)
    _invalid(params, {"Seat": 0}, links)
    _invalid(params, {}, [{"target": {}, "inputs": {}, "expression": "x"}])
    for expression in ("h+unknown", "10.2", "h.__class__", "h+", "sqrt(-h)"):
        bad = links[0].model_copy(update={"expression": expression})
        _invalid(params, {}, [bad])
    links[0].inputs["h"].parameter = "Unknown"
    _invalid(params, {}, links, "Assembly.Unknown")
    links[0].inputs["h"].parameter = ""
    _invalid(params, {}, links)


@pytest.mark.parametrize("name", ["", " ", "1x", "a-b", "for", "a.b", "pi", "round", "sqrt"])
def test_aliases_are_valid_expression_variables(name):
    with pytest.raises(ValidationError):
        ParameterLink(target=_ref("Seat", "Width"), inputs={name: _ref("Guide", "Width")}, expression=name)


def test_strict_declarations_and_model_qualified_names():
    with pytest.raises(ValidationError):
        ParameterRef(model=" Plate", parameter="Pitch")
    with pytest.raises(ValidationError):
        ParameterRef(model="Plate", parameter=2)
    with pytest.raises(ValidationError):
        ParameterLink(target=_ref("Seat", "Width"), inputs={}, expression="1")
    with pytest.raises(ValidationError):
        ParameterLink(target=_ref("Seat", "Width"), inputs={"w": _ref("Guide", "Width")}, expression="w", unit="mm")
    # A repeated name in different models must not create a false self-cycle.
    link = ParameterLink(target=_ref("B", "X"), inputs={"源": _ref("A", "X")}, expression="源 * sin(90)")
    assert expand_updates({"A": {"X": 3}, "B": {"X": 3}}, {"A": {"X": 4}}, [link])[0]["B"] == {"X": 4}
