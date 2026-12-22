"""Occurrence-specific permissions for exact SolidWorks interference reports."""
from copy import deepcopy
import math

import pytest

from cadmcp.interference_policy import select_adjustment


def _case():
    # Fictional end overlap. Permissions are independent test inputs, never
    # obtained from the CAD file names.
    hit = dict(components=["Seat-1", "Cover-1"], volume_mm3=224.99999999999912,
               location=dict(centroid_mm=[-18.5, 9.044118172064515e-17, 14.750000000000002],
                             body_box_mm=[-20., -15., 13.500000000000007, -16.999999999999998,
                                          15.000000000000007, 16.]))
    report = dict(ok=True, method="exact", count=1, interferences=[hit], unconfirmed_interferences=[],
                  file="Demo.SLDASM", references=["Seat.SLDPRT", "Cover.SLDPRT"])
    sources = {"Seat-1": "other", "Cover-1": "machined"}
    regions = [dict(occurrence="Cover-1", name="TopEnd", box_mm=[-20, -15, 13, -16, 15, 16])]
    return report, sources, regions


def _held(*args):
    result = select_adjustment(*args)
    assert result["status"] == "hold" and result["candidate"] is None and result["issues"]
    assert result["production_release"] is False
    return result["issues"]


def test_single_permitted_occurrence_independent_of_pair_order_and_no_mutation():
    args = _case()
    report, _, regions = args
    hit, = report["interferences"]
    for _ in range(2):
        before = deepcopy(args)
        result = select_adjustment(*args)
        assert result == dict(status="candidate", candidate=regions[0], issues=[], production_release=False)
        result["candidate"]["box_mm"][0] = 0
        assert args == before
        hit["components"].reverse()


@pytest.mark.parametrize("source", ["purchased", "standard", "workpiece", "reference", "other"])
def test_explicit_region_cannot_override_protection(source):
    report, sources, regions = _case()
    sources["Seat-1"] = source
    assert select_adjustment(report, sources, regions)["status"] == "candidate"
    regions.append({**regions[0], "occurrence": "Seat-1"})
    assert _held(report, sources, regions) == ["protected_region"]
    _held(report, sources, regions[1:])


def test_unknown_occurrence_source_or_ambiguous_path_never_default_to_machined():
    report, sources, regions = _case()
    for other in (None, {}, {"Cover-1": "machined"}, {**sources, "Seat-1": "unknown"},
                  {**sources, "Seat-1": []}, {**sources, "seat-1": "machined"}):
        _held(report, other, regions)
    report["interferences"][0]["components"][1] = "SubAssembly/Cover-1"
    _held(report, sources, regions)
    sources["SubAssembly/Cover-1"] = "machined"
    assert _held(report, sources, regions) == ["no_candidate"]
    regions[0]["occurrence"] = "SubAssembly/Cover-1"
    assert select_adjustment(report, sources, regions)["status"] == "candidate"


def test_no_tie_breaking_between_occurrences_or_overlapping_named_regions():
    report, sources, regions = _case()
    sources["Seat-1"] = "machined"
    region, = regions
    assert _held(report, sources, []) == ["no_candidate"]
    assert _held(report, sources, regions + [region]) == ["duplicate_region"]
    for second in (dict(region, occurrence="Seat-1"), dict(region, name="Side")):
        assert _held(report, sources, [second, region]) == ["ambiguous_candidate"]
    # A second region away from the collision is not a competing candidate.
    remote = dict(region, occurrence="Seat-1", box_mm=[0, 0, 0, 1, 2, 3])
    assert select_adjustment(report, sources, [remote, region])["candidate"] == region


@pytest.mark.parametrize("i,value", [(0, -19.99), (1, -14.99), (2, 13.51),
                                    (3, -17.01), (4, 14.99), (5, 15.99)])
def test_centroid_inside_authorized_region_is_insufficient(i, value):
    report, sources, regions = _case()
    regions[0]["box_mm"][i] = value
    assert _held(report, sources, regions) == ["no_candidate"]


@pytest.mark.parametrize("change", [
    {"ok": False}, {"ok": 1}, {"method": "exact_with_placeholders"}, {"method": "aabb"},
    {"count": 0}, {"count": 2}, {"count": True}, {"count": 1.0}, {"interferences": None},
    {"unconfirmed_interferences": [{}]}, {"unconfirmed_interferences": None},
    {"placeholder_instances": ["Placeholder-1"]}, {"partial_occurrence_paths": True},
])
def test_only_confirmed_exact_reports_with_complete_identities(change):
    report, sources, regions = _case()
    _held(report | change, sources, regions)


def test_require_explicit_measurement_fields_and_one_body_even_for_the_same_pair():
    report, sources, regions = _case()
    for key in ("ok", "method", "count", "interferences", "unconfirmed_interferences"):
        altered = report.copy()
        del altered[key]
        _held(altered, sources, regions)
    hit, = report["interferences"]
    for n in (0, 2):
        _held(dict(report, count=n, interferences=[hit] * n), sources, regions)


@pytest.mark.parametrize("change", [
    {"components": ["Seat-1", "Seat-1"]}, {"components": ["Seat-1", "Cover-1", "Extra"]},
    {"components": ["", "Cover-1"]}, {"volume_mm3": True}, {"volume_mm3": 0},
    {"volume_mm3": math.nan}, {"volume_mm3": math.inf}, {"volume_mm3": 226},
    {"location": None}, {"location": {}}, {"possible": True},
])
def test_invalid_hit_or_missing_measurement(change):
    report, sources, regions = _case()
    report["interferences"][0].update(change)
    _held(report, sources, regions)


@pytest.mark.parametrize("change", [
    {"centroid_mm": [-16, 0, 14]}, {"centroid_mm": [0, math.nan, 14]},
    {"body_box_mm": [-20, -17, -15, 15, 13.5, 16]}, {"body_box_mm": [0] * 6},
    {"body_box_mm": None}, {"body_box_mm": [-20, -15, 13.5, -17, math.inf, 16]},
])
def test_inconsistent_location(change):
    report, sources, regions = _case()
    report["interferences"][0]["location"].update(change)
    _held(report, sources, regions)


@pytest.mark.parametrize("change", [
    {"name": " "}, {"occurrence": None}, {"occurrence": "Unknown"}, {"name": ["bad"]},
    {"box_mm": [0, 1]}, {"box_mm": [-20, -15, False, -16, 15, 16]},
    {"box_mm": [-20, -15, 13, -16, math.inf, 16]}, {"box_mm": [0] * 6},
])
def test_invalid_region_or_missing_name(change):
    report, sources, regions = _case()
    _held(report, sources, [regions[0] | change])
