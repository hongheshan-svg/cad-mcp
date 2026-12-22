import math
from types import SimpleNamespace as NS

import pytest

from cadmcp.pin_lead import LeadSearch, compare_leads


OLD = dict(length_mm=45., diameter_mm=10., shoulder_span_mm=37., groove_mm=1.1,
           root_diameter_mm=9.6, source_lead_mm=.5, source_tip_mm=9.)


def fixture(**changes):
    study = dict(basis="test", number="PIN-1", material="45", lengths_mm=[.5, 1.5, 2.4],
                 tips_mm=[5.6, 8.5, 9., 9.2], length_lower_mm=44.9, groove_shift_mm=.05,
                 lead_tolerance_mm=.04, tip_tolerance_mm=.06, land_min_mm=.7, entry_offset_mm=.22, free_depth_mm=.55)
    study.update(changes)
    axis = NS(radial_error_mm=.0016, offset_yz_mm=(0., 0.))
    eye = NS(radial_error_mm=.0025, offset_yz_mm=(.0012, .0026))
    tool = NS(name="push", pad_radius_mm=3., margin_mm=.4)
    return NS(pin_lead=LeadSearch(**study), tools=[tool], finger_search=NS(tool=tool.name),
              fits=NS(eye_mm=[9.996, 10.021], bore_mm=[10.019, 10.044], shoulders_mm=[36.96, 37.07], groove_mm=[1.1, 1.17],
                      pin_mm=[9.944, 9.969]), retainer=NS(shoulder_span_mm=37., groove_mm=1.1, root_diameter_mm=9.6),
              pin_entry=NS(length_upper_mm=45.12, negative_ear=axis, eye=eye, positive_ear=axis,
                           centering=NS(range_mm=.06), travel_tilt_deg=.008))


def compare(s):
    return compare_leads(s, OLD, s.tools[0])


def test_caps_land_and_distinct_entry_conditions():
    r = compare(fixture())
    assert len(r["rows"]) == 12
    choice = r["rows"][r["eligible"][0]]
    assert choice["lead_mm"] == 1.5 and choice["tip_diameter_mm"] == 8.5
    assert choice["free_depth_mm"] == pytest.approx(1.019944)
    assert choice["min_land_mm"] == pytest.approx(1.155)
    assert choice["reserves_mm"]["end_pad"] == pytest.approx(.82)
    assert "outside_original_stock" in r["rows"][7]["issues"]
    assert "end_pad" in r["rows"][4]["issues"]
    assert "lead_capture" in r["rows"][2]["issues"]
    assert "remaining_land" in r["rows"][9]["issues"]
    assert "lead_offset_exceeds_centering_range" in r["issues"]
    assert not any(r[k] for k in ("transition_verified", "production_release", "cost_verified"))


def test_parallel_axis_depth_and_equality_rejected():
    s = fixture(lengths_mm=[1.5], tips_mm=[8.5])
    s.pin_entry.travel_tilt_deg = 0.
    depth = (4.998-.0025-math.hypot(.0012, .0026)-.22-4.28)*1.46/(4.9845-4.28)
    row, = compare(s)["rows"]
    assert row["free_depth_mm"] == pytest.approx(depth)
    s.pin_lead.free_depth_mm = depth
    assert not compare(s)["eligible"]


@pytest.mark.parametrize("changes", [dict(lengths_mm=[1.5, 1.5]), dict(tips_mm=[9., 9.]),
                                     dict(lead_tolerance_mm=.5), dict(tip_tolerance_mm=5.6),
                                     dict(length_lower_mm=46.), dict(land_min_mm=0.)])
def test_invalid_study(changes):
    with pytest.raises(ValueError):
        compare(fixture(**changes))


def test_no_available_design():
    s = fixture()
    s.pin_entry.positive_ear.offset_yz_mm = (.5, .9)
    assert "no_screened_pin_lead" in compare(s)["issues"]
    s.fits.eye_mm = None
    assert compare(s)["issues"] == ["eye_limits_missing"]
    assert not compare(s)["rows"]


def test_modified_pair_and_on_demand_preflight(svc):
    pytest.importorskip("OCP")
    from cadmcp.gateway.checked_build import CheckedBuild, build_checked
    from cadmcp.gateway.clevis_design import _pin_steps
    from cadmcp.lead_pin_native import compile_lead_pin
    from cadmcp.learn.lead_pin import make_lead_pin
    from cadmcp.learn.pin_lead import redesign
    from cadmcp.learn.step_pair import _mounted

    dims = {k: v for k, v in OLD.items() if not k.startswith("source_")}
    pin = make_lead_pin(**dims, lead_mm=.5, tip_diameter_mm=9.)
    body = _mounted(pin, [[0., 0., 1., -22.5], [1., 0., 0., 4.], [0., 1., 0., 5.]], copy=False)
    files = {}
    r, modified = redesign(fixture(), body, [4., 5.], files.__setitem__)
    assert modified is not None and set(files) == {"lead-pin.step"}
    assert r["change"]["removed"]["count"] == 2 and not r["change"]["added"]["count"]
    r["native"] = compile_lead_pin(**r["dimensions"], part_no="PIN-1", material="45", material_density_kg_m3=7850)
    data = dict(pin_lead=r, issues=r["issues"], finger=dict(entry=dict(rows={}), eligible=[]))
    assert not _pin_steps(data)
    data["finger"].update(eligible=[2], entry=dict(accepted={"2": ["tool"]}))
    trial = _pin_steps(data)
    assert trial["dry_run"] and not trial["production_release"] and trial["assembly_issues"]
    req = CheckedBuild(change_id=svc.change_begin("pin")["change_id"], steps=trial["steps"])
    dry = build_checked(svc, req)
    assert dry["ok"] and dry["dry_run"] and len(dry["steps"]) == 2
    assert dry["steps"][0]["estimate"]["volume_mm3"] == pytest.approx(r["proof"]["volume_mm3"])
    assert dry["steps"][1]["dimensions"] == 11
    files.clear()
    failed, model = redesign(fixture(free_depth_mm=2.), body, [4., 5.], files.__setitem__)
    assert not files and model is None and not failed["eligible"]
    s = fixture()
    s.fits.pin_mm[1] = 10.1
    with pytest.raises(ValueError, match="stock"):
        redesign(s, body, [4., 5.], files.__setitem__)
