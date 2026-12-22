import hashlib

import pytest

from cadmcp.errors import CadError
from cadmcp.gateway.thread_review import review_seat_faces
from cadmcp.learn.seat_faces import compare_faces
from cadmcp.policy import Policy


def _fixture():
    rows, rings = [], []
    for i, (x, y) in enumerate([(10, -20), (10, 20), (40, -20), (40, 20)]):
        z = 5 if i < 2 else -5
        rows.append(dict(shoulder_face=i+1, entries_mm=[(x, y, z)], exits_mm=[(x, y, -z)],
                         shoulder_mm=(x, y, z/5), seat_diameter_mm=10., bore_diameter_mm=6.,
                         observed_depths_mm=[4.]))
        rings += [dict(center_mm=(100+x, 100+y), diameter_mm=d) for d in (6, 10)]
    report = dict(source_solid_count=1, candidates=rows, frame=dict(observed_bounds_mm=[None, None, (-5, 5)]))
    seat = dict(count=2, bore_mm=6., seat_mm=10., depth_mm=4., face_mark="反面",
                leader=dict(tip_mm=(110, 75), elbow_mm=(110, 60)))
    return report, rings, [seat]


def test_keep_both_projections_and_do_not_choose_from_the_marker():
    report, rings, seats = _fixture()
    result = compare_faces(report, rings, seats)
    assert result["status"] == "hold" and not result["production_release"] and not result["face_verified"]
    near, far = [v["targets"][0] for v in result["views"]]
    assert "callout_count_mismatch" in result["unresolved"]
    assert [len(v["locations"]) for v in result["views"]] == [4, 4]
    assert (near["status"], near["shoulder_face"]) == ("reverse_conflict", 1)
    assert (far["status"], far["shoulder_face"]) == ("reverse_candidate", 2)
    seats[0]["leader"] = dict(tip_mm=(140, 75), elbow_mm=(140, 60))
    assert [v["targets"][0]["status"] for v in compare_faces(report, rings, seats)["views"]] == [
        "reverse_candidate", "reverse_conflict"]


@pytest.mark.parametrize("problem,status", [
    ("unmarked", "face_unmarked"), ("missing", "unresolved"), ("wrong_depth", "target_conflict"),
    ("duplicate", "unresolved")])
def test_partial_or_inconsistent_leader_evidence(problem, status):
    report, rings, seats = _fixture()
    if problem == "unmarked":
        del seats[0]["face_mark"]
    elif problem == "missing":
        del seats[0]["leader"]
    elif problem == "duplicate":
        rings.append(rings[1])
    else:
        seats[0]["depth_mm"] = 5
    result = compare_faces(report, rings, seats)
    assert [v["targets"][0]["status"] for v in result["views"]] == [status, status]


def test_reject_ambiguous_pattern_and_nonaxial_bores():
    report, rings, seats = _fixture()
    seats[0]["count"] = 4
    rings += [dict(r, center_mm=(r["center_mm"][0]+80, r["center_mm"][1])) for r in rings]
    result = compare_faces(report, rings, seats)
    assert not result["views"]
    assert result["unresolved"] == ["positive_z_missing_or_ambiguous", "negative_z_missing_or_ambiguous"]
    report["candidates"][0]["shoulder_mm"] = (10.1, -20, 1)
    with pytest.raises(ValueError, match="full-thickness"):
        compare_faces(report, rings, seats)


def test_mismatched_digest_before_reading_shapes(tmp_path):
    pdf, step = tmp_path / "A.pdf", tmp_path / "A.step"
    pdf.write_bytes(b"changed")
    step.write_bytes(b"model")
    policy = Policy(tmp_path/"work", tmp_path/"release", [tmp_path])
    with pytest.raises(CadError, match="digest mismatch"):
        review_seat_faces(policy, str(step), str(pdf), hashlib.sha256(b"model").hexdigest(), "0"*64)
