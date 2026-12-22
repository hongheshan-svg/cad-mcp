from copy import deepcopy

import pytest

from cadmcp.learn.plate_pdf import bind_review, compare_text
from cadmcp.learn.step_plate import draft_plate
from test_plate_pdf import sheet
from test_step_flange import _sample


def _draft(tmp_path, solid=True):
    path = tmp_path/"plate.step"
    path.write_bytes(_sample(solid_hub=solid)[0])
    draft = draft_plate(path, name="Fixture", material="Q235")
    if solid:
        for i in range(4):
            draft["coaxial_surfaces"].append(dict(shell=100+i, face="both", surface_diameter_mm=4, span_mm=12))
            draft["sleeve_walls"].append(dict(target=f"Bores2[{i}]", shell=100+i, diameter_mm=4, assessment="thin"))
    return draft


def test_spaced_thread_and_register_limit(tmp_path):
    draft = _draft(tmp_path)
    original = deepcopy(draft)
    result = compare_text(draft, "plate", sheet("4-M 4 THRU\n42 -0.04\n-0.06\n4- 6 3\n4 THRU"))
    assert draft == original
    thread, = result["pdf_threads"]
    assert thread["thru_marked"] and not thread["thread_confirmed"]
    assert thread["candidate_targets"] == [f"Bores2[{i}]" for i in range(4)]
    assert "surface_without_thread_callout" not in result["issues"]
    candidate = result["pdf_limits"][0]["register_candidate"]
    assert candidate["diameter_range_mm"] == [41.94, 41.96]
    assert candidate["minimum_gap_mm"] == .47
    assert candidate["location"] == "tip"
    expanded = [r for r in candidate["sites"] if r["auxiliary_envelope"]]
    assert len(expanded) == 4 and all(r["gap_mm"] == [.47, .48] for r in expanded)
    bind_review(draft, dict(result, pdf_sha256="a"*64))
    assert draft["status"] == "hold"
    assert any("0.47 mm" in note for note in draft["drawing"]["notes"])
    assert draft["part"]["features"] == original["part"]["features"]


def test_annular_root_grows_towards_drill(tmp_path):
    result = compare_text(_draft(tmp_path, False), "plate", sheet("42-0.03\n-0.05"))
    candidate = result["pdf_limits"][0]["register_candidate"]
    assert candidate["location"] == "root" and candidate["minimum_gap_mm"] == 1.015
    assert all(r["gap_mm"] == [1.015, 1.025] for r in candidate["sites"])


@pytest.mark.parametrize("label, issue", [
    ("42 -0.05\n-0.03", "register_tolerance_invalid"),
    ("42 -0.03\n-0.05\n42 +0.02\n-0.05", "register_tolerance_ambiguous"),
    ("42 -0.8\n-1.0", "register_gap_contact"),
])
def test_limit_conflict(tmp_path, label, issue):
    result = compare_text(_draft(tmp_path), "plate", sheet(label))
    assert issue in result["issues"] and result["status"] == "hold"
    if issue != "register_gap_contact":
        assert all("register_candidate" not in limit for limit in result["pdf_limits"])


@pytest.mark.parametrize("label", ["3-M 4 THRU", "4-M4 THRU\n4-M 4", "4-M 4 通孔"])
def test_thread_candidates_require_unique_shells(tmp_path, label):
    draft = _draft(tmp_path)
    if label.endswith("孔"):
        draft["sleeve_walls"][0]["shell"] = draft["sleeve_walls"][1]["shell"]
    result = compare_text(draft, "plate", sheet(label))
    assert "thread_assignment_unresolved" in result["issues"]
    assert all("candidate_targets" not in thread for thread in result["pdf_threads"])
