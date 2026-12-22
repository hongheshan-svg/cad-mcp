"""Finished wall geometry must agree with the requested sites as well as the wizard."""
import math
from types import SimpleNamespace

import anyio
import pytest
from legacy import write_legacy
from pydantic import ValidationError

from cadmcp.adapters.solidworks.hole_faces import read_faces
from cadmcp.hole_check import HoleCheck, check_hole_callouts


ROUND = dict(name="A", type="simple", size="Ø11.0", standard="GB", diameter_mm=11)
SLOT = dict(name="B", type="counterbore_slot", size="M6", standard="ISO", slot_width_mm=6.6,
            slot_length_mm=20.3, counterbore_width_mm=11, counterbore_depth_mm=6.4)
SITE = dict(start_mm=[-10, -12.5, 5], end_mm=[-10, -6.5, 5])
SLOT_SITE = dict(start_mm=[0, 0, 0], end_mm=[0, 0, 10], other_mm=[0, 13.7, 0])


def _part(definition, faces):
    feature = {"name": definition["name"], "type": "HoleWzd", "hole_definition": dict(definition, status="read")}
    if faces is not None:
        feature["hole_faces"] = {"status": "read", "faces": faces}
    return {"kind": "part", "configuration": "Default", "features": [feature]}


def _check(definition, sites, faces):
    spec = HoleCheck(configuration="Default", holes=[dict(definition, wall_sites=sites)])
    return check_hole_callouts(_part(definition, faces), spec)


def _arc(center, d):
    return {"center_mm": center, "diameter_mm": d}


def _round(x):
    return {"kind": "cylinder", "diameter_mm": 11, "reversed": True, "area_mm2": math.pi * 11 * 6,
            "arcs": [_arc([x, y, 5], 11) for y in (-6.5, -12.5)], "lines": []}


def _slot():
    # Independent construction in the X/Y plane. Narrow walls run from Z=0 to 3.6.
    faces, shoulder_arcs, shoulder_lines = [], [], []
    for d, z0, z1 in [(6.6, 0, 3.6), (11, 3.6, 10)]:
        for y in [13.7, 0]:
            arcs = [_arc([0, y, z], d) for z in (z1, z0)]
            lines = [([x, y, z0], [x, y, z1]) for x in (-d/2, d/2)]
            faces.append(dict(kind="cylinder", diameter_mm=d, reversed=True, area_mm2=math.pi*d*(z1-z0)/2,
                              arcs=arcs, lines=lines))
            shoulder_arcs.append(_arc([0, y, 3.6], d))
        for x in [-d/2, d/2]:
            corners = [(x, 0, z0), (x, 0, z1), (x, 13.7, z1), (x, 13.7, z0)]
            lines = list(zip(corners, corners[1:] + corners[:1]))
            faces.append(dict(kind="plane", area_mm2=13.7*(z1-z0), arcs=[], lines=lines))
            shoulder_lines.append([(x, 13.7, 3.6), (x, 0, 3.6)])
    faces.append(dict(kind="plane", area_mm2=13.7*4.4+math.pi*(5.5**2-3.3**2),
                      arcs=shoulder_arcs, lines=shoulder_lines))
    return faces


def test_match_two_y_bores_by_position_not_order():
    right = dict(start_mm=[10, -6.5, 5], end_mm=[10, -12.5, 5])
    result = _check(ROUND, [SITE, right], [_round(10), _round(-10)])
    assert result["ok"]
    row = result["holes"][0]
    assert row["dimension_text"] == "Φ11"
    assert row["geometry"]["sites"][0]["matched_faces"] == [1]


@pytest.mark.parametrize("sites,faces", [
    ([SITE], None), ([SITE], []), ([SITE], [_round(10)]), ([SITE, SITE], [_round(-10)]),
    ([SITE], [_round(-10), _round(-10)]), ([SITE], [_round(-10), _round(10)]),
    ([SITE], [dict(_round(-10), reversed=False)]), ([SITE], [dict(_round(-10), area_mm2=100)]),
    ([SITE], [dict(_round(-10), diameter_mm=11.1)]),
    ([dict(SITE, end_mm=[-10, 12.5, 5])], [_round(-10)]),
])
def test_reject_wrong_geometry_even_when_definition_matches(sites, faces):
    result = _check(ROUND, sites, faces)
    assert not result["ok"]
    row = result["holes"][0]
    assert "dimension_text" not in row and row["geometry"]["ok"] is False


def test_slot_endpoints_can_be_reversed_in_plane():
    reverse = dict(start_mm=[0, 13.7, 0], end_mm=[0, 13.7, 10], other_mm=[0, 0, 0])
    for site in [SLOT_SITE, reverse]:
        result = _check(SLOT, [site], list(reversed(_slot())))
        assert result["ok"]
        assert len(result["holes"][0]["geometry"]["sites"][0]["matched_faces"]) == 9


@pytest.mark.parametrize("field", ["shoulder", "line", "round_end", "wrong_side", "width", "shoulder_depth"])
def test_slot_needs_two_complete_layers_and_shoulder(field):
    faces = _slot()
    site = SLOT_SITE
    if field == "shoulder":
        faces.pop()
    if field == "line":
        faces[2]["lines"].pop()
    if field == "round_end":
        faces[0]["area_mm2"] *= 2
    if field == "wrong_side":
        site = dict(start_mm=[0, 0, 10], end_mm=[0, 0, 0], other_mm=[0, 13.7, 10])
    if field == "width":
        faces[4]["diameter_mm"] = 10.99
    if field == "shoulder_depth":
        faces[-1]["arcs"][0]["center_mm"][2] += .01
    result = _check(SLOT, [site], faces)
    assert not result["ok"] and "dimension_text" not in result["holes"][0]


@pytest.mark.parametrize("spec,sites", [
    (ROUND, []), (ROUND, [SLOT_SITE]), (ROUND, [dict(SITE, end_mm=SITE["start_mm"])]),
    (ROUND, [dict(SITE, start_mm=[1, 2, True])]), (ROUND, [dict(SITE, start_mm=[1, 2])]),
    (SLOT, [SITE]), (SLOT, [dict(SLOT_SITE, other_mm=[0, 20.3, 0])]),
    (SLOT, [dict(SLOT_SITE, other_mm=[0, 0, 13.7])]), (SLOT, [dict(SLOT_SITE, end_mm=[0, 0, 6.4])]),
])
def test_reject_bad_site_requests(spec, sites):
    with pytest.raises(ValidationError):
        _check(spec, sites, [])


def test_com_failure_discards_all_partial_faces():
    ex = SimpleNamespace(_qi=lambda obj, name: obj)
    feature = SimpleNamespace(Name="X", GetFaces=lambda: [None])
    assert read_faces(ex, feature)["status"] == "unreadable"
    feature.GetFaces = lambda: []
    assert read_faces(ex, feature)["status"] == "no_faces"


def test_geometry_request_through_mcp(svc, tmp_path, monkeypatch):
    from cadmcp.gateway.server import init

    src = write_legacy(tmp_path / "designs" / "OLD")
    svc.policy.read_allow.append((tmp_path / "designs").resolve())
    svc.change_begin("OLD", sources=[str(src)])
    adapter = svc.targets[svc._session().target_id].adapter
    server = init(svc)
    calls = []

    def measure(path, features):
        calls.append(features)
        return _part(ROUND, [_round(-10)])

    async def run():
        async def read(params):
            response = await server.call_tool("cad_inspect_existing", {
                "file": "Bracket.mprt", "hole_check": {"configuration": "Default", "holes": [params]}})
            return response.structured_content["hole_check"]

        request = dict(ROUND, wall_sites=[SITE])
        assert not (await read(request))["ok"]
        monkeypatch.setattr(adapter, "inspect_with_hole_walls", measure, raising=False)
        await read(ROUND)
        assert not calls
        assert (await read(request))["ok"]
        assert calls == [["A"]]

    anyio.run(run)
