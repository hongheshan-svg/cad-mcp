import pytest

from cadmcp.assembly_breakdown import DefinitionTree, plan_definition_review


def test_screen_member_geometry():
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Pnt
    from cadmcp.learn.step_members import screen_member
    from cadmcp.learn.step_pair import _volume

    outer = BRepPrimAPI_MakeBox(100, 30, 20).Shape()
    inner = BRepPrimAPI_MakeBox(gp_Pnt(-1, 2, 2), 102, 26, 16).Shape()
    tube = BRepAlgoAPI_Cut(outer, inner).Shape()
    assert screen_member(outer, _volume(outer)) is None
    row = screen_member(tube, _volume(tube))
    assert row["axis"] == "x" and row["inner_loops"] == 1
    assert row["center_mm"] == pytest.approx([50, 15, 10])
    assert row["end_margins_mm"] == pytest.approx([2]*4)
    assert row["end_area_mm2"] == pytest.approx(184)
    assert not row["requires_feature_review"]
    from OCP.gp import gp_Ax2, gp_Dir
    drill = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(50, 15, -1), gp_Dir(0, 0, 1)), 3, 22).Shape()
    drilled = BRepAlgoAPI_Cut(tube, drill).Shape()
    row = screen_member(drilled, _volume(drilled))
    assert row["requires_feature_review"]
    assert row["volume_delta_mm3"] == pytest.approx(36*3.14159265359)
    assert {b["side"] for b in row["side_bands"]} == {"+z", "-z"}
    assert len(row["side_bands"]) == 2
    for band in row["side_bands"]:
        assert band["span_mm"] == pytest.approx(2)
        assert band["diameter_mm"] == pytest.approx(6)
        assert band["station_mm"] == pytest.approx(50)
    blind = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(50, 15, -1), gp_Dir(0, 0, 1)), 3, 2).Shape()
    shallow = BRepAlgoAPI_Cut(tube, blind).Shape()
    result = screen_member(shallow, _volume(shallow))
    assert not result["side_bands"]
    fragment, = result["cylinder_fragments"]
    assert fragment["diameter_mm"] == pytest.approx(6)
    assert fragment["normal"] == "z"
    assert fragment["max_mm"]-fragment["min_mm"] == pytest.approx(1)
    assert row["cylinder_fragments"] == []

    # Interrupted inner faces must not be promoted to a complete circular band.
    slot = BRepPrimAPI_MakeBox(gp_Pnt(40, 14, 17), 20, 2, 5).Shape()
    interrupted = BRepAlgoAPI_Cut(drilled, slot).Shape()
    result = screen_member(interrupted, _volume(interrupted))
    assert [band["side"] for band in result["side_bands"]] == ["-z"]
    fragment, = result["cylinder_fragments"]
    assert fragment["station_mm"] == pytest.approx(50)
    assert fragment["area_mm2"] < 12*3.14159265359


@pytest.mark.parametrize("change", ["valid", "duplicate", "index", "volume", "review", "length"])
def test_member_binding(change):
    member = dict(body_index=1, axis="x", center_mm=[50, 15, 10], section_mm=[30, 20],
                  length_mm=100, inner_loops=1, end_margins_mm=[2]*4, end_area_mm2=184,
                  volume_mm3=18390, volume_delta_mm3=10, requires_feature_review=True)
    leaf = dict(definition="#2", name="Tube", body_volumes_mm3=[18390],
                local_size_mm=[100, 30, 20], member_candidates=[member])
    if change == "duplicate":
        leaf["member_candidates"].append(member)
    elif change == "index":
        member["body_index"] = 2
    elif change == "volume":
        member["volume_mm3"] = 18200
    elif change == "review":
        member["requires_feature_review"] = False
    elif change == "length":
        member["length_mm"] = 110
    request = DefinitionTree(sha256="a"*64, rows=[dict(path=[], name="Frame", definition="#1"),
                              dict(path=["x"], name="Tube", definition="#2")],
                             geometry=dict(sha256="a"*64, solids=[leaf], identity_verified=False,
                                           production_release=False))
    if change == "valid":
        result = plan_definition_review(request)
        assert result["tasks"][0]["geometry"]["member_candidates"] == [member]
        assert not result["production_release"]
    else:
        with pytest.raises(ValueError, match="member"):
            plan_definition_review(request)


@pytest.mark.parametrize("change", ["valid", "repeated", "axis", "mouth", "station", "span", "diameter"])
def test_member_side_band_consistency(change):
    from cadmcp.assembly_breakdown import MemberCandidate, _member_row

    band = dict(side="+z", diameter_mm=6, span_mm=2, station_mm=50, mouth_mm=[50, 15, 20])
    changes = dict(axis=dict(side="+x"), mouth=dict(mouth_mm=[50, 15, 19]), station=dict(station_mm=51),
                   span=dict(span_mm=20), diameter=dict(diameter_mm=31))
    band.update(changes.get(change, {}))
    member = MemberCandidate(body_index=1, axis="x", center_mm=[50, 15, 10], section_mm=[30, 20],
                             length_mm=100, inner_loops=1, end_margins_mm=[2]*4, end_area_mm2=184,
                             volume_mm3=18343.451332235383, volume_delta_mm3=56.548667764617,
                             requires_feature_review=True, side_bands=[band]*(2 if change == "repeated" else 1))
    if change == "valid":
        row = _member_row(member)
        assert abs(row["unexplained_volume_mm3"]) < 1e-8
        assert row["requires_feature_review"]
    else:
        with pytest.raises(ValueError, match="side band"):
            _member_row(member)


@pytest.mark.parametrize("error", [None, "outside", "axis", "excess_area", "station", "reversed"])
def test_fragment_does_not_contribute_full_bore_volume(error):
    from cadmcp.assembly_breakdown import MemberCandidate, _member_row

    fragment = dict(normal="z", diameter_mm=6, station_mm=50, axis_point_mm=[50, 15, 0],
                    min_mm=18, max_mm=20, faces=2, area_mm2=20)
    fragment.update({"outside": dict(max_mm=23), "axis": dict(normal="x"), "station": dict(station_mm=25),
                     "excess_area": dict(area_mm2=99), "reversed": dict(max_mm=17)}.get(error, {}))
    member = MemberCandidate(body_index=1, axis="x", center_mm=[50, 15, 10], section_mm=[30, 20],
                             length_mm=100, inner_loops=1, end_margins_mm=[2]*4, end_area_mm2=184,
                             volume_mm3=18370, volume_delta_mm3=30, requires_feature_review=True,
                             cylinder_fragments=[fragment], side_bands=[])
    if error:
        with pytest.raises(ValueError, match="fragment"):
            _member_row(member)
    else:
        result = _member_row(member)
        assert result["cylinder_fragments"] == [fragment]
        assert not result["side_bands"] and "unexplained_volume_mm3" not in result
