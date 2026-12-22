import math
from types import SimpleNamespace

import pytest

from cadmcp.learn.insertion_neighbor import _host_path
from cadmcp.turned_evidence import companion_review


def check_lines(monkeypatch, lines):
    monkeypatch.setattr("cadmcp.turned_evidence._purchase_lines", lambda *args: lines)
    req = SimpleNamespace(expected_sha256="d"*64, page=1, revision="A0",
                          drawing=SimpleNamespace(part_no="rodA0"))
    host = SimpleNamespace(part_no="nutA1")
    evidence = SimpleNamespace(external_thread=SimpleNamespace(diameter_mm=16, pitch_mm=1.5),
                               notes=["配作rodA0"])
    return companion_review(req, b"", None, host, evidence)


@pytest.mark.parametrize("refs,status", [
    ([], "not_found"), (["与“nutA0”"]*2, "review_required"),
    (["与“nutA1”", "与“nutA0”"], "review_required"), (['与"nutA1"'], "matched")
])
def test_cross_revision(monkeypatch, refs, status):
    result = check_lines(monkeypatch, ["M16X1.5", *refs])
    assert result["reverse_reference"] == status
    assert result["host_note_names_companion"]
    assert not result["production_release"]


@pytest.mark.parametrize("lines", [["M16X2"], ["M16X1.5", "M16X2"], ["M14X1.5"]])
def test_reject_pitch(monkeypatch, lines):
    with pytest.raises(ValueError, match="companion_pitch"):
        check_lines(monkeypatch, lines)


def path(side="from_high_x", offset=0, obstruction=False):
    pytest.importorskip("OCP")
    from cadmcp.learn.port_body import _turned, _cut

    sign = 1 if side == "from_high_x" else -1
    def cylinder(a, b, r, y=0):
        return _turned((0, y, 0), (sign, 0, 0), [(a, r), (b, r)])

    stock = cylinder(-3, 6.75, 11)
    rod = _cut(stock, cylinder(0, 8, 7, offset))
    if obstruction:
        from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse
        from OCP.TopAbs import TopAbs_SOLID
        from OCP.TopExp import TopExp_Explorer
        # A post within the pilot projects into the host wall.
        rod = TopExp_Explorer(BRepAlgoAPI_Fuse(rod, cylinder(-1, 3, .35, 5.5)).Shape(),
                              TopAbs_SOLID).Current()
    host = _cut(cylinder(0, 17, 8), cylinder(-1, 18, 4.5))
    outer = [("外圆", "X", 0, min(0, sign*17), max(0, sign*17), 16, 16)]
    return _host_path(rod, host, outer, side, sign*10, dict(diameter_mm=16, pitch_mm=1.5))


@pytest.mark.parametrize("side", ["from_high_x", "from_low_x"])
def test_continuous_stock_sweep(side):
    result = path(side)
    assert result["pitch_intervals"] == 4.5
    assert result["pilot_diameter_mm"] == 14
    assert result["final_solid_overlap_mm3"] == pytest.approx(math.pi*(8**2-7**2)*6.75)
    assert result["outside_zone_mm3"] == pytest.approx(0)
    assert result["status"] == "thread_zone_only" and not result["tooth_profile_verified"]


def test_reject_off_axis_pilot():
    with pytest.raises(ValueError, match="coaxial_pilot"):
        path(offset=.4)


def test_core_not_masked_by_pilot():
    result = path(obstruction=True)
    assert result["status"] == "outside_zone_risk"
    assert result["outside_zone_mm3"] > .5
