"""A dangling drawing ordinate needs both a datum and an independent reference to the target rim."""
from copy import deepcopy
from types import SimpleNamespace

import anyio
import pytest
from legacy import write_legacy

from cadmcp.adapters.solidworks.executor import OpFailed
from cadmcp.adapters.solidworks.ordinate_repair import _verify_projection
from cadmcp.edit import parse_edits
from cadmcp.ordinate_candidates import ordinate_review


def _view():
    zero = dict(kind="ordinate", name="D1@A", annotation_id="D1", axis="x", scale=3, nominal=True, associative=True,
                dangling=False, print_nominal={"text": "0"}, value_mm=0., references_mm=[[75., 140.], [75., 100.]])
    loose = dict(zero, name="D2@A", annotation_id="D2", dangling=True, associative=False,
                 print_nominal={"text": "15.5"}, value_mm=15.5, references_mm=[[121.5, 132.], [121.5, 132.]])
    diameter = dict(kind="diameter", name="RD2@A", value_mm=7, associative=True, attached_centers_mm=[[5, 4.5, -3.5]])
    rim = dict(center_mm=[5, 4.5, -3.5], diameter_mm=7, center_on_sheet_mm=[121.5, 132.])
    return dict(sheet="Sheet1", view="Front", configuration="Default", model="P.SLDPRT",
                dimensions=[zero, loose, diameter], repair_circles=[rim])


def _review(view):
    return ordinate_review({"views": [view]})


def test_candidate_round_trip_and_real_zero_on_opposite_side():
    view = _view()
    result, = _review(view)
    edit, = parse_edits([result["edit"]])
    assert result["status"] == "candidate" and result["diameter_dimensions"] == ["RD2@A"]
    assert edit.center_mm == (5, 4.5, -3.5) and edit.value_mm == 15.5
    assert edit.expected_projection.center_on_sheet_mm == (121.5, 132.)
    # A drawing deliberately dimensioned from the right has positive displayed values too.
    view["dimensions"][0]["references_mm"] = [[168., 125.], [168., 140.]]
    assert _review(view)[0]["edit"]["expected_projection"]["datum_mm"] == 168.
    view["dimensions"][1].update(dangling=False, associative=True)
    assert not _review(view)


@pytest.mark.parametrize("fault", [
    "not_dangling", "multiple_zeros", "unattached_zero", "datum_offset", "no_zero", "wrong_axis",
    "wrong_scale", "missing_text", "moved_text_value", "unmeasured", "no_rim", "another_hole",
    "concentric", "wrong_diameter", "other_rim", "no_attachment", "no_configuration", "invalid_witness",
    "stale_witness", "wrong_annotation", "partial_zero", "overridden", "zero_witness",
])
def test_never_guess_an_ordinate_edit(fault):
    v = _view()
    zero, loose, diameter = v["dimensions"]
    rim, = v["repair_circles"]
    if fault == "not_dangling":
        loose["dangling"] = False
    elif fault == "multiple_zeros":
        v["dimensions"].append(deepcopy(zero))
    elif fault == "unattached_zero":
        zero["associative"] = False
    elif fault == "datum_offset":
        zero["references_mm"][1][0] += 3
    elif fault == "no_zero":
        v["dimensions"].remove(zero)
    elif fault == "wrong_axis":
        loose["axis"] = "y"
    elif fault == "wrong_scale":
        loose["scale"] = .5
    elif fault == "missing_text":
        loose["print_nominal"] = None
    elif fault == "moved_text_value":
        loose["print_nominal"]["text"] = "15"
    elif fault == "unmeasured":
        v.pop("repair_circles")
    elif fault == "no_rim":
        v["repair_circles"] = []
    elif fault == "another_hole":
        rim["center_on_sheet_mm"][1] += 1
    elif fault == "concentric":
        v["repair_circles"].append(dict(rim, diameter_mm=9.5))
    elif fault == "wrong_diameter":
        diameter["value_mm"] = 8
    elif fault == "other_rim":
        diameter["attached_centers_mm"][0][2] += 1
    elif fault == "no_attachment":
        diameter["associative"] = False
    elif fault == "no_configuration":
        v["configuration"] = ""
    elif fault == "invalid_witness":
        loose["references_mm"][0][0] = float("nan")
    elif fault == "stale_witness":
        loose["references_mm"][1][1] += .05
    elif fault == "wrong_annotation":
        loose["annotation_id"] = zero["annotation_id"]
    elif fault == "partial_zero":
        zero["references_mm"].pop()
    elif fault == "overridden":
        loose["nominal"] = False
    elif fault == "zero_witness":
        loose["value_mm"] = 0
    result = _review(v)
    assert result and all("edit" not in row for row in result)
    if fault == "not_dangling":
        assert result[0]["status"] == "attachment_unverified"


@pytest.mark.parametrize("fault", ["datum", "axis", "configuration", "mirror", "same_x", "missing", "stale"])
def test_projection_pins_both_coordinates_during_native_repair(fault):
    edit, = parse_edits([_review(_view())[0]["edit"]])
    view = SimpleNamespace(ReferencedConfiguration="Default")
    axis, origin, point = 0, [.075, .14, 0], [.1215, .132, 0]
    refs = [point.copy(), point.copy()]
    _verify_projection(edit, view, axis, origin, point, refs)
    _verify_projection(edit, view, axis, origin, point, None)
    if fault == "datum":
        origin[0] += .001
    elif fault == "axis":
        axis = 1
    elif fault == "configuration":
        view.ReferencedConfiguration = "other"
    elif fault == "mirror":
        point[0] = 2 * origin[0] - point[0]
    elif fault == "same_x":
        point[1] += .01
    elif fault == "missing":
        refs.clear()
    elif fault == "stale":
        refs[1][0] += .001
    with pytest.raises(OpFailed):
        _verify_projection(edit, view, axis, origin, point, refs)


def test_mcp_inspect_returns_only_candidate_no_write(svc, tmp_path, monkeypatch):
    from cadmcp.gateway.server import init

    src = write_legacy(tmp_path / "designs" / "OLD")
    svc.policy.read_allow.append((tmp_path / "designs").resolve())
    svc.change_begin("OLD", sources=[str(src)])
    drawing = svc._session().work / "Bracket.mdrw"
    before = drawing.read_bytes()
    adapter = svc.targets[svc._session().target_id].adapter
    server = init(svc)
    monkeypatch.setattr(adapter, "inspect_with_view_layout", lambda _: {"kind": "drawing",
                        "view_layout": {"views": [_view()]}}, raising=False)

    async def run():
        reply = await server.call_tool("cad_inspect_existing", {"file": drawing.name, "view_layout": True})
        row, = reply.structured_content["view_layout"]["ordinate_review"]
        assert row["edit"]["op"] == "reattach_ordinate"
        assert row["edit"]["expected_projection"]["axis"] == "x"

    anyio.run(run)
    assert drawing.read_bytes() == before
