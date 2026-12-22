"""Design intent for a round groove must be independent of the measured geometry."""
import json

import pytest

from cadmcp import mounting_coverage
from cadmcp.ir.assembly import AssemblySpec, ClearanceGroove, MountingSite
from cadmcp.mounting_policy import parse_baselines
from cadmcp.site_evidence import site_mismatch


def _plain_wall():
    return dict(tap="Plate", plate="Rail", entry_mm=[-37., 0., 18.], inward=[-1., 0., 0.],
                drill_diameter_mm=4.2, drill_depth_mm=13., clearance_diameter_mm=5.5, web_mm=7.5,
                hole_type="counterbore", seat_diameter_mm=10., seat_depth_mm=5.6)


def _site(**changes):
    groove = dict(basis="Rail section A revision 1", offset_mm=[0., -2.4, 0.], radius_mm=.55)
    return dict(_plain_wall(), clearance_groove=groove | changes)


def _baseline(*sites):
    return dict(project="Study", assembly="Lift", part_no="TEST-01", source="Independent schedule",
                revision="R1", configurations={"Plate": "Default", "Rail": "As machined"}, required=list(sites))


def _assembly(site):
    return AssemblySpec(name="Lift", part_no="TEST-01", title="Lift",
                        components=[dict(id=name, source="part:" + name) for name in ("Plate", "Rail")],
                        mounting_sites=[site])


def test_legacy_site_and_schedule_serialization_are_unchanged():
    old = _plain_wall()
    for site in (old, dict(old, clearance_groove=None)):
        obj = MountingSite.model_validate(site)
        assert obj.model_dump_json() == json.dumps(old, separators=(",", ":"))
        assert _assembly(obj).model_dump(mode="json")["mounting_sites"] == [old]
        baseline, = parse_baselines([_baseline(site)])
        assert baseline.model_dump(mode="json") == _baseline(old)
    grooved = MountingSite.model_validate(_site())
    assert isinstance(grooved.clearance_groove, ClearanceGroove)
    assert grooved.clearance_groove.offset_mm == (0, -2.4, 0)
    assert _assembly(grooved).model_dump(mode="json")["mounting_sites"] == [_site()]


def test_typed_policy_and_editable_spec_do_not_share_a_groove():
    raw = MountingSite.model_validate(_site())
    assembly = _assembly(raw)
    schedule, = parse_baselines([_baseline(assembly.mounting_sites[0])])
    assembly.mounting_sites[0].clearance_groove.radius_mm = .551
    assert schedule.required[0].clearance_groove.radius_mm == raw.clearance_groove.radius_mm == .55
    schedule.required[0].clearance_groove.offset_mm = (1, 0, 0)
    with pytest.raises(ValueError):
        parse_baselines([schedule])
    with pytest.raises(ValueError):
        mounting_coverage.check_mounting_coverage(schedule.required, [raw], {})


def test_rotated_joint_frame_has_a_signed_transverse_offset():
    site = dict(_site(offset_mm=(-1.92, 1.44, 0)), inward=[.6, .8, 0])
    assert MountingSite.model_validate(site).clearance_groove.offset_mm == (-1.92, 1.44, 0)
    with pytest.raises(ValueError, match="perpendicular"):
        MountingSite.model_validate(dict(_site(offset_mm=(-1.92, -1.44, 0)), inward=site["inward"]))


@pytest.mark.parametrize("patch", [
    dict(basis=""), dict(basis="  "), dict(basis=" Section A"), dict(basis=True), dict(basis=None),
    dict(unknown=1), dict(offset_mm=[0, -2.4]), dict(offset_mm=[0, -2.4, 0, 1]),
    dict(offset_mm=[0, -2.4, False]), dict(offset_mm=[0, "2.4", 0]), dict(offset_mm={0, 2, 3}),
    dict(offset_mm=[0, float("inf"), 0]), dict(offset_mm=[0, float("nan"), 0]),
    dict(offset_mm=[1e-5, -2.4, 0]), dict(offset_mm=[0, 0, 0]), dict(offset_mm=[0, 2.2, 0]),
    dict(offset_mm=[0, 2.19, 0]), dict(offset_mm=[0, 2.75, 0]), dict(offset_mm=[0, 2.8, 0]),
    dict(radius_mm=2.4), dict(radius_mm=2.5), dict(radius_mm=0), dict(radius_mm=-1),
    dict(radius_mm=True), dict(radius_mm="0.55"), dict(radius_mm=float("nan")), dict(radius_mm=float("inf")),
])
def test_invalid_groove_rejected_for_both_drawing_and_policy(patch):
    site = _site(**patch)
    with pytest.raises(ValueError):
        _assembly(site)
    with pytest.raises(ValueError):
        parse_baselines([_baseline(site)])


@pytest.mark.parametrize("key", ["basis", "offset_mm", "radius_mm"])
def test_each_groove_field_is_required(key):
    site = _site()
    del site["clearance_groove"][key]
    with pytest.raises(ValueError):
        MountingSite.model_validate(site)


@pytest.mark.parametrize("patch", [dict(web_mm=.55), dict(web_mm=.54),
                                   dict(hole_type="plain", seat_depth_mm=None, seat_diameter_mm=None)])
def test_groove_cannot_reach_shoulder_or_be_declared_on_plain_hole(patch):
    with pytest.raises(ValueError):
        MountingSite.model_validate(_site() | patch)


@pytest.mark.parametrize(("required", "declared"), [
    (_site(), _plain_wall()), (_plain_wall(), _site()), (_site(), _site(basis="Revision 2")),
    (_site(), _site(offset_mm=[0, 2.4, 0])), (_site(), _site(offset_mm=[0, 0, -2.4])),
    (_site(), _site(radius_mm=.550001)), (_site(), _site(offset_mm=[0, -2.400001, 0])),
])
def test_even_successful_measurement_cannot_hide_a_changed_declaration(monkeypatch, required, declared):
    def measured(data):
        assert data["sites"] == [required]
        return {"sites": [{"issues": []}]}

    monkeypatch.setattr(mounting_coverage, "check", measured)
    parts = {"Rail": {}, "Plate": {}}
    baseline, = parse_baselines([_baseline(required)])
    assert mounting_coverage.check_mounting_coverage(baseline.required, [required], parts)["passed"]
    result = mounting_coverage.check_mounting_coverage(baseline.required, [declared], parts)
    assert result["measured_matched"] == 1 and result["matched"] == 0 and not result["passed"]
    row, = result["sites"]
    assert row["issues"] == ["declaration_mismatch"]
    assert row["declared_differences"] == {"clearance_groove": declared.get("clearance_groove")}


def test_groove_does_not_create_a_second_site_or_replace_unavailable_walls():
    with pytest.raises(ValueError, match="duplicate mounting requirement"):
        parse_baselines([_baseline(_site(), _plain_wall())])
    result = mounting_coverage.check_mounting_coverage([_site()], [_site()], {})
    assert not result["passed"] and result["sites"][0]["issues"] == ["missing_measurement"]


def test_project_requires_independent_groove_and_unique_faces_per_site():
    sites = [MountingSite.model_validate(dict(_site(), entry_mm=[-37., 0., z])) for z in (18., 49.)]
    rows = [dict(entry_mm=list(site.entry_mm), tap="Plate", plate="Rail", issues=[],
                 matches=dict(drill=[i], clearance=[2*i], seat=[2*i+1]),
                 clearance_groove=dict(basis=site.clearance_groove.basis, shoulders=[i], rejected=[]))
            for i, site in enumerate(sites)]
    proof = dict(sites=rows)
    assert site_mismatch("mounting", sites, proof) is None
    second = rows[1]
    rows[1] = rows[0]
    assert site_mismatch("mounting", sites, proof)["reason"] == "entry_mm"
    rows[1] = second
    second["matches"]["drill"] = [0]
    assert site_mismatch("mounting", sites, proof)["reason"] == "drill"
    second["matches"]["drill"] = [1]
    for groove in (None, dict(basis="unknown", shoulders=[1], rejected=[]),
                   dict(basis=sites[1].clearance_groove.basis, shoulders=[0], rejected=[])):
        second["clearance_groove"] = groove
        assert site_mismatch("mounting", sites, proof)["reason"] == "clearance_groove"
