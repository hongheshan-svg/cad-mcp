import hashlib
import math

import pytest

from cadmcp.indexed_samples import IndexedSamples, check_samples
from cadmcp.learn.mounting_seats import measure_device, measure_mounting_seats
from cadmcp.learn.seat_access import SeatAccess
from test_indexed_samples import catalog, request, samples
from test_mounting_seats import part


def gauge(outer=12., inner=8.5, extra=0., length=12.):
    return dict(basis="sleeve trial", start_mm=0., radial_allowance_mm=extra,
                bands=[dict(outer_mm=outer, inner_mm=inner, length_mm=length)])


def access(tech, *, z=0., other=None, normal=-1.):
    refs = {} if other is None else {"fixture": dict(file="f.step", sha256=hashlib.sha256(other).hexdigest())}
    return SeatAccess(basis="test", tools=tech, neighbors=refs, exit_margin_mm=1.,
                      sites={"A": dict(center_mm=[0., 0., z], bore_mm=5.5, outward=[0., 0., normal])})


def test_separate_intersection_reserve_and_contact():
    req = access({"socket": gauge(14., 10.5), "nut": gauge(10.16, 0., .22), "touch": gauge(10.5, 0.),
                  "pin": gauge(7., 0., .25)}, z=.1)
    result = measure_mounting_seats(part(pocket=.1), access=req)["access"]
    rows = result["paths"]["A"]
    assert result["clear_at_all_sites"] == ["pin"] and not result["motion_authorized"]
    assert rows["socket"]["status"] == "blocked"
    h, = rows["socket"]["hits"]
    assert h["common_mm3"] == pytest.approx(math.pi*(7**2-5.25**2)*.1)
    assert h["withdrawal_first_contact_mm"] == 0. and h["timing"] == "at_start"
    assert rows["nut"]["status"] == "review"
    assert [h["radial_allowance_mm"] for h in rows["nut"]["hits"]] == [.22]
    assert rows["touch"]["status"] == "review" and rows["touch"]["hits"][0]["status"] == "contact"


def test_sleeve_passes_but_solid_extension_hits_during_travel():
    pytest.importorskip("OCP")
    from cadmcp.learn.bench_export import _roundtrip
    from cadmcp.learn.spacer_fit import _box

    other = _roundtrip({"post": _box((-1., -1., -13.), (1., 1., -12.))})[1]
    tech = {"tube": gauge(length=5.), "driver": gauge(length=5.)}
    tech["driver"]["bands"].append(dict(outer_mm=16., inner_mm=0., length_mm=3.))
    req = access(tech, other=other)
    r = measure_mounting_seats(part(), access=req, load=lambda f: other)["access"]
    assert r["clear_at_all_sites"] == ["tube"]
    row = r["paths"]["A"]["driver"]
    hit, = row["hits"]
    assert row["status"] == "blocked" and hit["band"] == 2 and hit["part"] == "fixture"
    assert hit["timing"] == "during_stroke"
    assert hit["withdrawal_first_contact_mm"] == pytest.approx(4., abs=1e-5)
    assert hit["insertion_first_contact_mm"] == pytest.approx(row["stroke_mm"]+5.-13., abs=1e-5)
    assert hit["common_mm3"] == pytest.approx(4.)
    with pytest.raises(ValueError, match="digest"):
        measure_mounting_seats(part(), access=req, load=lambda f: b"wrong file")


def test_no_arbitrary_or_duplicate_start_points():
    data = part()
    with pytest.raises(ValueError, match="distinct"):
        measure_mounting_seats(data, access=access({"tool": gauge()}, normal=1.))
    req = access({"tool": gauge()})
    req.sites["B"] = req.sites["A"]
    with pytest.raises(ValueError, match="distinct"):
        measure_mounting_seats(data, access=req)
    with pytest.raises(ValueError, match="wall"):
        access({"tool": gauge(3., 4.)})


def oriented(data, direction):
    measured, probe = measure_device(data)
    ref = dict(file="device.step", sha256=measured["sha256"], provenance="reconstruction",
               basis="test", valve_outward=direction)
    q = IndexedSamples.model_validate(dict(request().model_dump(), device=ref, variants=catalog()))
    return check_samples(q, *samples(od=13., pad=1.2, height=4.7), device=measured, device_probe=probe)


def test_oriented_recess_can_filter_one_direction_without_waiving_plate_contact():
    data = part(pocket=.1, recess_radius=6.)
    r = oriented(data, [0., 0., -1.])
    assert r["trial"]["geometry_only"] == ["valve40"]
    assert "valve_tool_path" in r["trial"]["options"]["plate40"]["issues"]
    assert {v["option"] for v in r["variants"]["geometry_only"]} == {"valve40"}
    paths = r["device_check"]["valve_paths"]
    signatures = {(p["radius_mm"], p["radial_allowance_mm"], p["depth_mm"]) for p in paths}
    assert len(paths) == len(signatures)
    for option in r["trial"]["options"].values():
        path = paths[option["valve_path_index"]]
        assert path["depth_mm"] == option["sides"]["valve"]["depth_mm"]
        assert len(path["paths"]) == 2
    assert not r["device_check"]["interface_confirmed"] and not r["purchase_authorized"]
    for axis in ([0., 0., 1.], [1., 0., 0.]):
        r = oriented(data, axis)
        assert r["device_check"]["issues"] and not r["variants"]["geometry_only"]


def test_remote_projection_does_not_block_local_paths():
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse
    from cadmcp.learn.bench_export import _roundtrip
    from cadmcp.learn.channel_export import _solid
    from cadmcp.learn.spacer_fit import _box
    from cadmcp.learn.step_pair import _read

    body = _read(part())
    boss = _box((8., 7., -9.), (12., 9., 1.))
    data = _roundtrip({"device": _solid(BRepAlgoAPI_Fuse(body, boss).Shape())})[1]
    r = oriented(data, [0., 0., -1.])
    assert len(r["trial"]["geometry_only"]) == 2
    assert all(item["status"] == "clear" and item["stroke_mm"] >= 10.-1e-5
               for path in r["device_check"]["valve_paths"] for item in path["paths"])
