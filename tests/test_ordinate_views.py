"""Drawing ordinate checks must preserve the datum side and every coordinate."""
from pathlib import Path
from runpy import run_path

import pytest
from pydantic import ValidationError
from test_view_dimensions import _data, _pdf, _plan, _verify

from cadmcp.view_dimensions import ViewDimensionCheck

plan = run_path(str(Path(__file__).parents[1] / "skills/mechanical-drawing/scripts/plan_plate_ordinates.py"))["plan"]


def _fixture(tmp_path):
    path = tmp_path / "plate.pdf"
    _pdf(path, ("0", "7"))
    request = _plan().model_dump()
    a, b = request["views"]
    a["scope"] = "ordinates"
    a["dimensions"].extend(b["dimensions"])
    a["dimensions"][0]["value_mm"] = 0
    data = _data(tmp_path / "Bracket.mprt")
    front, side = data["views"]
    front["dimensions"].extend(side["dimensions"])
    for i, (target, dim) in enumerate(zip(a["dimensions"], front["dimensions"], strict=True)):
        y = 62 - i * 3.5
        target["ordinate"] = dict(axis="y", datum_mm=62, witness_mm=y)
        dim.update(kind="ordinate", name=f"D{i}", axis="y", scale=.5, references_mm=[[30, y], [80, y]],
                   value_mm=i * 7, dangling=False)
        dim["print_nominal"]["text"] = str(i * 7)
    front["dimensions"].append(dict(kind="diameter", name="Hole"))
    data["views"].pop()
    request["views"].pop()
    return path, request, data


def test_ordinate_scope_reports_each_excluded_callout(tmp_path):
    path, req, data = _fixture(tmp_path)
    result = _verify(path, ViewDimensionCheck(**req), data)
    assert [d["printed"] for d in result["view_dimension_checks"]] == ["0", "7"]
    assert result["excluded_dimensions"] == [dict(name="Hole", kind="diameter", sheet="Sheet1", view="A")]
    req["views"][0].pop("scope")
    with pytest.raises(ValueError, match="expected 2 dimensions"):
        _verify(path, ViewDimensionCheck(**req), data)
    data["views"][0]["dimensions"].pop()
    assert "excluded_dimensions" not in _verify(path, ViewDimensionCheck(**req), data)


@pytest.mark.parametrize("fault", [
    "axis", "mirror", "second", "scale", "missing", "unsupported", "dangling", "unassociated", "same_value_linear",
    "datum", "point", "shift", "missing_zero", "missing_scale", "nan", "extra", "overridden",
])
def test_inconsistent_native_ordinate_is_blocked(tmp_path, fault):
    path, req, data = _fixture(tmp_path)
    view = data["views"][0]
    zero, dim, other = view["dimensions"]
    if fault == "axis":
        dim["axis"] = "x"
    elif fault == "mirror":
        req["views"][0]["dimensions"][1]["ordinate"]["witness_mm"] = 65.5
    elif fault == "second":
        dim["references_mm"][1][1] = 65.5
    elif fault == "scale":
        dim["scale"] = .2
    elif fault == "missing":
        dim["references_mm"].pop()
    elif fault == "unsupported":
        other["kind"] = "unknown"
    elif fault == "dangling":
        dim["dangling"] = True
    elif fault == "unassociated":
        dim["associative"] = False
    elif fault == "same_value_linear":
        dim["kind"] = "linear"
    elif fault == "datum":
        zero["references_mm"][0][1] = 65
    elif fault == "point":
        dim["references_mm"][0][1] += .01
    elif fault == "shift":
        for d in req["views"][0]["dimensions"]:
            d["ordinate"]["datum_mm"] += 1
            d["ordinate"]["witness_mm"] += 1
    elif fault == "missing_zero":
        view["dimensions"].remove(zero)
    elif fault == "missing_scale":
        dim.pop("scale")
    elif fault == "nan":
        dim["references_mm"][0][1] = float("nan")
    elif fault == "extra":
        view["dimensions"].append(dim)
    elif fault == "overridden":
        dim["nominal"] = False
    with pytest.raises(ValueError):
        _verify(path, ViewDimensionCheck(**req), data)


@pytest.mark.parametrize("fault", ["no_zero", "no_point", "zero_twice", "datum_shift", "linear", "same_origin"])
def test_ordinate_plan_requires_one_datum_per_axis(tmp_path, fault):
    _, req, _ = _fixture(tmp_path)
    dims = req["views"][0]["dimensions"]
    if fault == "no_zero":
        dims.pop(0)
    elif fault == "no_point":
        dims.pop()
    elif fault == "zero_twice":
        dims.append(dims[0])
    elif fault == "datum_shift":
        dims[1]["ordinate"]["datum_mm"] += 1
    elif fault == "linear":
        dims[1].pop("ordinate")
    elif fault == "same_origin":
        dims[1]["ordinate"]["witness_mm"] = 62
    with pytest.raises(ValidationError):
        ViewDimensionCheck(**req)


def _plate():
    base = dict(entmode=2, extrusion=[0, 0, 1], user_text="<>")
    records = [dict(base, entity="DIMENSION_ORDINATE", flag2=x, flag=166 if x else 38, def_pt=[25, 100],
                    feature_location_pt=[25 + index * 16, 100 - index * 6], text_midpt=[18 + index * 16, 100 - index * 6])
               for x in (1, 0) for index in (0, 1)]
    records.append(dict(base, entity="DIMENSION_LINEAR", xline1_pt=[25, 15], xline2_pt=[25, 16],
                        dim_rotation=1.57079632679, text_midpt=[40, 40]))
    return records


def _request(records):
    return plan({"OBJECTS": records}, file="P.SLDDRW", model="P.SLDPRT", configuration="Default", sheet="One",
                front="Front", side="Right", scale=.2)


def test_skill_extracts_witness_not_jogged_label():
    front, side = _request(_plate())["view_dimensions"]["views"]
    assert front["scope"] == "ordinates"
    assert [d["value_mm"] for d in front["dimensions"]] == [0, 80, 0, 30]
    assert front["dimensions"][3]["ordinate"] == dict(axis="y", datum_mm=100, witness_mm=94)
    assert side["dimensions"][0]["value_mm"] == 5


@pytest.mark.parametrize("index,change", [
    (0, {"flag": 38}), (0, {"flag2": 0}), (1, {"user_text": "80"}), (1, {"invisible": 1}),
    (2, {"extrusion": [0, 0, -1]}), (2, {"entmode": 1}), (3, {"feature_location_pt": [4, float("inf")]}),
    (4, {"dim_rotation": 0}), (4, {"xline2_pt": [25, 15]}), (4, {"xline2_pt": [24, 16]}),
])
def test_skill_rejects_unsupported_dimensions(index, change):
    rows = _plate()
    rows[index].update(change)
    with pytest.raises(ValueError):
        _request(rows)
