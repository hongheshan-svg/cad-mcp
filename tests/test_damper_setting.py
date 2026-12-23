import pytest

from cadmcp.damper_setting import DamperSetting, plan_damper_setting


def settings(**updates):
    drive = dict(basis="test", axis="X", extends_toward="+", rail_mm=[-25., 140.],
                 carriage_mm=[48.4, 99.7], retracted_tip_mm=0., mating_face_mm=26.75,
                 projection_mm=11., stroke_mm=44., required_offsets_mm=[-1.5, 0.])
    data = dict(basis="geometry trial", drive=drive, seat_mm=[72.6, 86.6],
                rear_nut_mm=[76., 81.], front_nut_mm=[93., 98.], collar_mm=[98., 116.],
                free_tip_mm=124., stop_face_mm=119., rear_adjustment_mm=[-2.5, 2.5],
                compression_mm=[1.5, 5.], min_collar_gap_mm=.8, end_reserve_mm=.75, error_mm=.25,
                gauge=dict(part_no="Test-B", material="45#", width_mm=30., thickness_mm=4.))
    return dict(data, **updates)


def test_same_gauge_and_endpoint_despite_different_gaps():
    from cadmcp.ir import PartSpec, DrawingSpec
    from cadmcp.ir.resolve import resolve_part

    r = plan_damper_setting(settings())
    assert r["saved_nut_gap_mm"] == 12. and r["seat_thickness_mm"] == 14.
    assert r["saved_tip_gap_mm"] == -5. and r["rear_relative_shift_mm"] == -2.
    assert r["touch_offset_mm"] == 1.4 and r["body_shift_mm"] == -6.4
    assert not r["issues"] and not r["production_release"] and not r["motion_authorized"]
    assert r["endpoint_extension_mm"] == [40.9, 43.] and r["limiting"] == ["drive"]
    d = dict(settings()["drive"], carriage_mm=[46., 97.3], mating_face_mm=24.35)
    s = plan_damper_setting(settings(drive=d, rear_nut_mm=[79., 84.], front_nut_mm=[96., 101.],
                                     collar_mm=[101., 119.], free_tip_mm=127., seat_mm=[70.2, 84.2]))
    assert s["touch_offset_mm"] == 3.8 and s["body_shift_mm"] == -11.8
    assert s["endpoint_extension_mm"] == r["endpoint_extension_mm"] and s["gauge"] == r["gauge"]
    part = resolve_part(PartSpec(**s["gauge"]["part"]))
    assert (23., 15.) in part.profile.data["points"] and (31., 0.) in part.profile.data["points"]
    assert DrawingSpec(**r["gauge"]["drawing"]).title_block["designer"] == "AI"


@pytest.mark.parametrize("kwargs,issue", [
    (dict(rear_adjustment_mm=[0., 0.]), "rear_adjustment_out_of_range"),
    (dict(stop_face_mm=117.8), "no_proven_free_gap_at_reference"),
    (dict(min_collar_gap_mm=6.5), "empty_endpoint_window"),
    (dict(compression_mm=[6., 7.]), "empty_endpoint_window"),
    (dict(drive=dict(settings()["drive"], required_offsets_mm=[0., 6.])), "empty_endpoint_window"),
    (dict(drive=dict(settings()["drive"], required_offsets_mm=[-37., 0.])), "insufficient_return_reserve"),
])
def test_hold_if_constraints_conflict(kwargs, issue):
    report = plan_damper_setting(settings(**kwargs))
    assert issue in report["issues"] and report["endpoint_extension_mm"] is None and report["gauge"] is None


def test_boundary_and_invalid_inputs():
    r = plan_damper_setting(settings(compression_mm=[3.6, 5.]))
    assert r["endpoint_extension_mm"] == [43., 43.]
    assert plan_damper_setting(settings(compression_mm=[3.61, 5.]))["minimum_shortfall_mm"] == .01
    for kwargs in (dict(error_mm=True), dict(collar_mm=[99., 116.]), dict(rear_adjustment_mm=[1., 2.]),
                   dict(drive=dict(settings()["drive"], extends_toward="-"))):
        with pytest.raises(ValueError):
            DamperSetting(**settings(**kwargs))


def test_boolean_zero_never_clears_shared_interior(monkeypatch):
    pytest.importorskip("OCP")
    from cadmcp import damper_contact
    from test_guide_travel import box

    a, b = box(0, 0, 0, 4, 4, 4), box(2, 0, 0, 4, 4, 4)
    assert damper_contact._intersection(a, b)["volume_mm3"] == pytest.approx(32.)
    from cadmcp.geom import brep
    from cadmcp.learn import step_pair
    monkeypatch.setattr(brep, "boolean_overlap", lambda *_: (0., None))
    with pytest.raises(step_pair.ConflictingZero) as exc:
        step_pair._common(a, b)
    assert exc.value.witness["point_mm"] == pytest.approx([3., 2., 2.])
    conflict = damper_contact._intersection(a, b)
    assert conflict["status"] == "conflicting_zero" and conflict["overlap_detected"]
    assert conflict["volume_mm3"] is None and min(conflict["witness"]["distances_mm"]) > 0.
    assert damper_contact._intersection(a, box(4, 0, 0, 4, 4, 4))["status"] == "inconclusive"


def test_registered_trial_matches_bodies_by_projection_and_rejects_moved_stop():
    pytest.importorskip("OCP")
    from cadmcp.ir.assembly_resolve import identity
    from cadmcp.learn.step_pair import _bounds
    from test_guide_travel import box
    from test_rest_slide import source

    bodies = {"damper": [box(61, 0, 0, 63, 1, 1), box(93, 0, 0, 5, 2, 2), box(76, 0, 0, 5, 2, 2)],
              "seat": [box(72.6, 0, 0, 14, 2, 2)], "collar": [box(98, 0, 0, 18, 2, 2)],
              "stop": [box(119, 0, 0, 6, 3, 3)]}
    e = dict(structure="tree.json", structure_sha256="c"*64, configuration="Default",
             assembly_sha256="e"*64, reference_frame_mm=identity())
    snap = dict(native=[dict(path=[], definition="base.SLDASM|Default")], locations=[],
                configuration="Default", native_sha256={"base.SLDASM": "e"*64},
                part_bounds_mm={}, suppressed=[], ok=True)
    for i, (name, solids) in enumerate(bodies.items(), 1):
        ref = source(name, str(i))
        e[name] = dict(path=name, source=ref)
        snap["native_sha256"][ref["native"]] = ref["native_sha256"]
        row = dict(path=[name], definition=ref["native"]+"|Default")
        snap["native"].append(row)
        snap["locations"].append(dict(row, matrix_mm=identity()))
        snap["part_bounds_mm"][name] = [[*lo, *hi] for lo, hi in map(_bounds, solids)]

    def run():
        return plan_damper_setting(settings(evidence=e), snapshot=snap,
                                   load=lambda ref, count: list(bodies[ref.native.split(".")[0]]))

    report = run()
    assert not report["issues"] and report["geometry"]["trial_contacts"]["first_touch"]["area_mm2"] == pytest.approx(1.)
    assert report["geometry"]["saved"]["rear_seat"]["overlap_detected"]
    assert report["geometry"]["trial_gaps_mm"]["tip"] == pytest.approx(1.4)
    bodies["stop"] = [box(119, 5, 0, 6, 3, 3)]
    with pytest.raises(ValueError, match="bounds"):
        run()
    snap["part_bounds_mm"]["stop"] = [[119, 5, 0, 125, 8, 3]]
    report = run()
    assert "first_touch_contact_unproven" in report["issues"] and not report["gauge"]
    e["seat"]["source"]["native_sha256"] = "a"*64
    with pytest.raises(ValueError, match="digest"):
        run()
