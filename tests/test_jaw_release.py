"""The slot trial must include both sliders and retain independent seating evidence."""
import base64
from copy import deepcopy
from hashlib import sha256

import pytest
from pydantic import ValidationError

from cadmcp.ir.assembly_resolve import identity
from cadmcp.jaw_family import JawFamily, compare_jaws
from cadmcp.jaw_release import _obstruction
from test_jaw_fit import drive  # noqa: F401
from test_jaw_pickup import box
from test_jaw_transfer import args


def release():
    data = args()
    study = data["campaign"]
    row = study["routes"]["a"]
    row["obstacles"]["stop"]["drive_from_obstacle_mm"] = identity()
    study["routes"]["b"] = deepcopy(row)
    study["release"] = dict(basis="trial", carrier="stop", withdraw_mm=12, grid_mm=.1, extra_mm=.2)
    return data


def test_reopen_one_carrier_and_hold_any_loss_of_support(drive):
    def scene(_):
        return {"stop": box(-46, -25, -10, 7, 50, 20)}, None

    r = compare_jaws(JawFamily(**release()), drive, dict(a=box(), b=box()), load_scene=scene)
    c = r["campaign"]
    report = c["release"]
    carrier = report["carrier"]
    assert carrier["passed"] and len(carrier["pockets"]) == 2
    assert sha256(base64.b64decode(carrier["step_base64"])).hexdigest() == carrier["sha256"]
    assert report["status"] == "blocked" and not c["jobs"] and not c["selection"]["preferred"]
    for key, result in report["products"].items():
        assert result["contact_step_sha256"] == c["transfer"]["products"][key]["contact_step_sha256"]
        assert result["support"]["released"]["before_mm2"] == pytest.approx(144.)
        assert result["support"]["released"]["lost_mm2"] > 0
        assert "support_area_reduced" in result["issues"]
        for side in ("Minus", "Plus"):
            assert result["opening"][side]["original"]["status"] == "blocked"
            assert result["opening"][side]["revised"]["status"] == "clear"
        assert result["withdrawal"]["status"] == "clear"
        assert result["withdrawal_from_product"]["status"] == "clear"
    assert not report["production_release"] and not report["motion_authorized"]


def test_overlapping_occlusions_are_not_double_counted():
    head = dict(moving=dict(Product=box(), Minus=box(-39, -14, -3, 4, 2, 6),
                            Plus=box(-39, 12, -3, 4, 2, 6)),
                patches=[dict(center_mm=[-37, y, 0], area_mm2=24.) for y in (-12, 12)],
                minimum_mm2=20.)
    blind = box(-39, 11, -3, 2, 2, 6)
    r = _obstruction(head, {"first": blind, "second": blind})
    assert not r["Minus"]["insufficient"]
    assert r["Plus"]["insufficient"] and r["Plus"]["remaining_upper_mm2"] == pytest.approx(12.)


@pytest.mark.parametrize("fault", ["routes", "missing", "other", "multi", "margin"])
def test_require_shared_fixture_and_complete_coverage(fault):
    data = release()
    study = data["campaign"]
    item = study["routes"]["b"]["obstacles"]["stop"]
    if fault == "routes":
        del study["routes"]
    elif fault == "missing":
        del study["routes"]["a"]
    elif fault == "other":
        item["source"].sha256 = "c"*64
    elif fault == "multi":
        item["bodies"] = 2
    else:
        study["release"]["extra_mm"] = 0
    with pytest.raises(ValidationError):
        JawFamily(**data)
