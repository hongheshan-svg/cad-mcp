import hashlib

import pytest

from cadmcp.indexed_samples import IndexedSamples, check_samples
from test_indexed_joint import case


def request():
    files = {name: dict(file=name+".step", sha256=digit*64)
             for name, digit in zip(("cap", "washer", "nut"), "abc")}
    return IndexedSamples(layout=case(), basis="trial only", od_error_mm=.1, bore_error_mm=.1, **files)


def samples(length=40., od=11., pad=.9, height=3.9):
    cap = dict(length_mm=length, shank_mm=5., tip_chamfer_mm=.3, head_height_mm=5., head_diameter_mm=8.5)
    washer = dict(outer_mm=od, inner_mm=5.4, height_mm=pad)
    nut = dict(role="nut", bore_mm=5., envelope_mm=9.3,
               lands=[dict(center_mm=[z, 0., 0.], outer_mm=8.4, inner_mm=5.5) for z in (0., height)])
    return cap, washer, nut


def test_recheck_does_not_resize_or_reuse_the_original_choice():
    q = request()
    original = q.model_dump()
    r = check_samples(q, *samples())
    assert q.model_dump() == original
    assert r["fixed_plate"]["parameters"]["ArmHalf"] == 26.
    assert r["original"]["geometry_only"] == ["plate40", "valve40"]
    assert not r["trial"]["geometry_only"]
    for key in ("plate40", "valve40"):
        row = r["trial"]["options"][key]
        assert {"lip", "complete_thread", "long"} <= set(row["issues"])
        assert row["tail_mm"] == pytest.approx([4.31, 6.09])
        assert row["usable_nut_thread_mm"] == pytest.approx(2.98)
    limits = r["necessary_limits"]
    assert limits["nut_height_for_thread_mm"] == pytest.approx(4.12)
    assert limits["combined_height_for_tail_mm"]["plate40"] == pytest.approx([5.69, 7.91])
    assert 12.5 < limits["washer_od_for_lip_mm"] < 12.6 < limits["washer_od_ceiling_mm"]
    assert "short" in check_samples(q, *samples(35.))["trial"]["options"]["valve35"]["issues"]


def test_geometry_does_not_inherit_clearance_or_price():
    q = request()
    q.layout.fastening.thread_confirmed = True
    q.layout.fastening.interface_confirmed = True
    q.layout.fastening.options["plate40"].total_cost_minor = 123
    r = check_samples(q, *samples(od=13., pad=1.2, height=4.7))
    assert r["trial"]["geometry_only"] and not r["trial"]["review"]["preferred"]
    j = r["trial_fastening"]
    assert not j["thread_confirmed"] and not j["interface_confirmed"]
    assert j["options"]["plate40"]["total_cost_minor"] is None
    assert not r["production_release"] and not r["purchase_authorized"] and not r["motion_authorized"]


def test_mismatched_hardware():
    q = request()
    with pytest.raises(ValueError, match="distinct"):
        IndexedSamples.model_validate(dict(q.model_dump(), nut=q.washer))
    with pytest.raises(ValueError, match="length"):
        check_samples(q, *samples(25.))
    cap, washer, nut = samples()
    with pytest.raises(ValueError, match="bore"):
        check_samples(q, cap, washer, dict(nut, bore_mm=6.))
    with pytest.raises(ValueError, match="family"):
        check_samples(q, dict(cap, shank_mm=6.), washer, nut)


def test_tilted_washer_and_eccentric_hole():
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from cadmcp.learn.bench_export import _roundtrip
    from cadmcp.learn.channel_export import _solid
    from cadmcp.learn.fastener_step import measure_flat_washer
    from cadmcp.learn.step_access import _cylinder

    def ring(offset):
        axis = (0., .6, .8)
        outside = _cylinder((2., 3., 7.), axis, 5., 0., 1.)
        inside = _cylinder((2.+offset, 3., 7.), axis, 2.65, -1., 2.)
        return _roundtrip({"washer": _solid(BRepAlgoAPI_Cut(outside, inside).Shape())})[1]

    data = ring(0.)
    r = measure_flat_washer(data)
    assert r["sha256"] == hashlib.sha256(data).hexdigest()
    assert [r[k] for k in ("outer_mm", "inner_mm", "height_mm")] == pytest.approx([10., 5.3, 1.])
    with pytest.raises(ValueError):
        measure_flat_washer(ring(.1))


def catalog():
    def washer(d, source):
        return dict(basis=source, land_min_mm=12.9, od_max_mm=13.1, bore_min_mm=d-.1, bore_max_mm=d+.1,
                    relief_max_mm=5.6, runout_mm=.06, thickness_mm=1.2, thickness_error_mm=.12)

    end = dict(case()["fastening"]["nut"], height_mm=4.9)
    return dict(nominal_diameter_mm=5., pitch_mm=.8, basis="provisional family",
                washers={"A": washer(5.4, "first"), "B": washer(5.22, "second"), "C": washer(5.4, "copy")},
                nuts={"H": dict(nominal_diameter_mm=5., pitch_mm=.8, basis="high", end=end, thread_loss_mm=.8)})


def trial(variants, layout=None, length=40.):
    q = IndexedSamples.model_validate(dict(request().model_dump(), layout=layout or case(), variants=variants))
    return check_samples(q, *samples(length))["variants"]


def test_individual_and_combined_substitutions():
    v = trial(catalog())
    assert len(v["combinations"]) == 5
    assert not v["thread_verified"] and not v["purchase_authorized"] and not v["production_release"]
    assert len(v["geometry_only"]) == 4
    rows = {(r["washers"][0], r["nuts"][0]): r["options"]["plate40"] for r in v["combinations"]}
    assert rows["STEP", "H"]["issues"] == ["lip"]
    assert set(rows["A", "STEP"]["issues"]) == {"long", "complete_thread"}
    assert rows["B", "H"]["at_limit"] == ["washer_passage"]
    assert rows["A", "H"]["at_limit"] == []
    assert v["geometry_only"][0]["washers"] == ["A", "C"]
    assert rows["A", "H"]["tail_mm"] == pytest.approx([3.01, 4.79])
    assert rows["A", "H"]["nominal_grip_for_tail_and_start_mm"] == pytest.approx([21.59, 23.81])
    assert not trial(catalog(), length=35.)["geometry_only"]


@pytest.mark.parametrize("grip,issue", [(21.58, "long"), (21.59, None), (23.81, None), (23.82, "short")])
def test_grip_interval_against_recalculation(grip, issue):
    layout = case()
    layout["fastening"]["valve_grip_mm"] = grip
    r = trial(catalog(), layout)["combinations"][-1]["options"]["plate40"]
    assert r["issues"] == ([issue] if issue else [])


def test_reject_wrong_pitch_invalid_hardware_and_tight_tool_access():
    data = catalog()
    h = data["nuts"]["H"]
    data["nuts"]["fine"] = dict(h, pitch_mm=.5)
    data["nuts"]["bad"] = dict(h, end=dict(h["end"], relief_max_mm=11.))
    h["end"]["tool_diameter_mm"] = 30.
    result = trial(data)
    assert not result["geometry_only"]
    for row in result["combinations"]:
        if row["nuts"] == ["fine"]:
            assert row["issues"] == ["thread_family"] and not row["options"]
        elif row["nuts"] == ["bad"]:
            assert row["issues"] == ["invalid_replacement_limits"] and not row["options"]
        elif row["nuts"] == ["H"]:
            assert "valve_radial" in row["options"]["plate40"]["issues"]


def test_oversize_washer_and_reserved_source_name():
    data = catalog()
    data["washers"] = {"wide": dict(data["washers"]["A"], land_min_mm=14.9, od_max_mm=15.1)}
    r = trial(data)
    assert not r["geometry_only"]
    assert "plate_edge" in r["combinations"][-1]["options"]["plate40"]["issues"]
    data["washers"]["STEP"] = data["washers"]["wide"]
    with pytest.raises(ValueError, match="reserved"):
        trial(data)
