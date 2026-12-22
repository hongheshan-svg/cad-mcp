"""The unloaded two-finger trial must bind the saved bodies before changeover."""
from copy import deepcopy

import pytest

from cadmcp.jaw_changeover import Changeover
from cadmcp.jaw_fit import design_jaws, verify_jaws
from cadmcp.learn.step_pair import _bounds, _mounted
from test_jaw_changeover import inputs, loaded
from test_jaw_fit import drive
from test_jaw_pickup import box


def _trial(drive):
    req = Changeover(**inputs()).trials[0]
    drive, finger, work, records = loaded(req, drive, box())
    report = design_jaws(req, drive, products={"case": work})
    structure, check = records["structure"], records["interference"]
    bounds = structure["part_bounds_mm"] = {}
    occurrences, parts, frames = {}, {}, {}
    for row in structure["locations"]:
        key, = row["path"]
        solids = drive[::-1] if key == "Drive" else [finger]
        frames[key] = deepcopy(row["matrix_mm"])
        bounds[key] = [list(sum(_bounds(_mounted(s, frames[key][:3])), ())) for s in solids]
        file, config = row["definition"].rsplit("|", 1)
        occurrences[key] = dict(file=file, configuration=config)
        parts[key] = dict(sha256=structure["native_sha256"][file], configuration=config)
    check.update(assembly_configuration="Main", occurrences=occurrences, slot_observation=dict(
        name="trial", method="exact", parts=parts, transforms_mm=frames, count=0, hits=[], unconfirmed_count=0))
    return (req, report, drive, finger, records), {"case": work}


def test_unloaded_mount_accepts_reordered_body_evidence_and_independent_poses(drive):
    args, products = _trial(drive)
    assert len(verify_jaws(*args, products=products)) == 2
    assert args[1]["readback"]["matched"]


@pytest.mark.parametrize("fault", [
    "same_file", "dirty", "part_root", "wrong_slider", "missing_body", "swapped_fingers",
    "missing_finger", "nonfinite", "config", "wrong_pose", "partial",
])
def test_unloaded_mount_rejects_contradictory_evidence_despite_zero_interference(drive, fault):
    args, products = _trial(drive)
    req, report, _, _, records = args
    structure, check = records["structure"], records["interference"]
    bounds = structure["part_bounds_mm"]
    if fault == "same_file":
        req.readback.finger.native_sha256 = req.drive.native_sha256
        for record in records.values():
            record["native_sha256"]["StepJaw.SLDPRT"] = req.drive.native_sha256
        for role in ("Minus", "Plus"):
            check["slot_observation"]["parts"][role]["sha256"] = req.drive.native_sha256
    elif fault == "dirty":
        structure["subassembly_save_flags"] = [["Drive"]]
    elif fault == "part_root":
        structure["native"][0]["definition"] = "trial.SLDPRT|Main"
        hashes = structure["native_sha256"]
        hashes["trial.SLDPRT"] = hashes.pop("trial.SLDASM")
        check["file"] = "trial.SLDPRT"
    elif fault == "wrong_slider":
        for i in (1, 4):
            bounds["Drive"][0][i] -= .5
    elif fault == "missing_body":
        bounds["Drive"].pop()
    elif fault == "swapped_fingers":
        bounds["Minus"], bounds["Plus"] = bounds["Plus"], bounds["Minus"]
    elif fault == "missing_finger":
        del bounds["Plus"]
    elif fault == "nonfinite":
        bounds["Minus"][0][0] = float("nan")
    elif fault == "config":
        check["assembly_configuration"] = "Open"
    elif fault == "wrong_pose":
        check["slot_observation"]["transforms_mm"]["Plus"][1][3] += .25
    else:
        del check["occurrences"]
    with pytest.raises(ValueError, match="distinct|assembly|body|bounds|interference"):
        verify_jaws(*args, products=products)
    assert "readback" not in report
