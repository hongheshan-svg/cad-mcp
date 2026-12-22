import hashlib

import pytest

from cadmcp.indexed_samples import IndexedSamples, check_samples
from cadmcp.learn.mounting_seats import measure_mounting_seats
from test_indexed_samples import catalog, request, samples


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


def run(data):
    m = measure_mounting_seats(data)
    ref = dict(file="body.step", sha256=m["sha256"], provenance="reconstruction", basis="test")
    q = IndexedSamples.model_validate(dict(request().model_dump(), device=ref, variants=catalog()))
    return check_samples(q, *samples(), device=m)


def test_single_matching_pair_stays_unconfirmed():
    r = run(part(rotated=True))
    d = r["device_check"]
    assert not d["issues"] and not d["interface_confirmed"] and d["provenance"] == "reconstruction"
    assert r["variants"]["geometry_only"] and not r["production_release"]


@pytest.mark.parametrize("changes,problem", [
    ({"pocket": 1.}, "grip"), ({"pocket": .1}, "seat_access_review"),
    ({"edge": 4.6}, "land"), ({"neighbor": True}, "land"),
    ({"centers": (0., 27., 54.)}, "ambiguous_pair"), ({"centers": (0., 28.)}, "no_matching_pair"),
])
def test_device_mismatch_blocks_even_previously_viable_alternatives(changes, problem):
    r = run(part(**changes))
    d = r["device_check"]
    assert problem in d["issues"] or any(problem in c["issues"] for c in d["candidates"])
    if changes.get("neighbor"):
        assert any(e["limiting_boundary"] == "cutout" for b in d["measurement"]["bores"] for e in b["ends"])
    assert not r["variants"]["geometry_only"] and not r["trial"]["geometry_only"]
    assert all("unresolved_device_seats" in opt["issues"] for c in r["variants"]["combinations"]
               for opt in c["options"].values())


def test_device_must_match_supplied_digest():
    ref = dict(file="device.step", sha256="d"*64, provenance="project", basis="test")
    q = IndexedSamples.model_validate(dict(request().model_dump(), device=ref))
    with pytest.raises(ValueError, match="together"):
        check_samples(q, *samples())
    with pytest.raises(ValueError, match="digest"):
        check_samples(q, *samples(), device={"sha256": "f"*64})
