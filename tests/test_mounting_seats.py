import hashlib

import pytest

from cadmcp.learn.mounting_seats import measure_mounting_seats
from test_indexed_samples import catalog, samples


def part(*, centers=(0., 27.), pocket=0., cross=False, blind=False, rotated=False, edge=10., neighbor=False,
         recess_radius=5.25):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from cadmcp.ir.assembly_resolve import rotate_xyz
    from cadmcp.learn.bench_export import _roundtrip
    from cadmcp.learn.channel_export import _solid
    from cadmcp.learn.spacer_fit import _box
    from cadmcp.learn.step_access import _cylinder
    from cadmcp.learn.step_pair import _mounted

    block = _box((-10., -10., 0.), (max(centers)+10., edge, 22.))

    def cut(p, axis, r, start, end):
        nonlocal block
        block = _solid(BRepAlgoAPI_Cut(block, _cylinder(p, axis, r, start, end)).Shape())

    for x in centers:
        cut((x, 0., 0.), (0., 0., 1.), 2.75, .5 if blind else -1., 24.)
        if pocket:
            cut((x, 0., 0.), (0., 0., 1.), recess_radius, -1., pocket)
    if neighbor:
        cut((0., 6., 0.), (0., 0., 1.), 1.5, -1., 24.)
    if cross:
        cut((0., 0., 6.), (1., 0., 0.), 1., -12., max(centers)+12.)
    if rotated:
        block = _mounted(block, rotate_xyz(27., 38., 12.)[:3])
    return _roundtrip({"body": block})[1]


def test_seat_depth_and_lands_independent_of_pose():
    data = part(pocket=1., rotated=True)
    r = measure_mounting_seats(data)
    assert r["sha256"] == hashlib.sha256(data).hexdigest()
    assert len(r["bores"]) == 2 and r["unpaired_rings"] == 2
    for b in r["bores"]:
        assert b["bore_mm"] == pytest.approx(5.5)
        assert b["axial_extent_mm"] == pytest.approx(22., abs=1e-5)
        assert b["grip_mm"] == pytest.approx(21.)
        assert sorted(e["land_diameter_mm"] for e in b["ends"]) == pytest.approx([10.5, 20.])
        assert sorted(e["inset_from_extent_mm"] for e in b["ends"]) == pytest.approx([0., 1.], abs=1e-5)


def test_no_credit_for_blind_or_cross_drilled_walls():
    for data in (part(blind=True), part(cross=True)):
        r = measure_mounting_seats(data)
        assert r["unpaired_rings"] and not r["bores"]
