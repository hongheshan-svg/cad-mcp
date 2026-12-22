import base64
from hashlib import sha256

import pytest
from pydantic import ValidationError

from cadmcp.jaw_campaign import JawCampaign, assess
from cadmcp.jaw_family import JawFamily, compare_jaws
from test_jaw_family import options
from test_jaw_fit import drive  # noqa: F401
from test_jaw_land import ribbed
from test_jaw_pickup import box


def offer(costs, risk=1):
    return dict(basis="trial", pair_cost_minor=costs, change_minutes=3, residual_risk=risk,
                manufacturing=1, installation=1)


def proposal():
    return dict(basis="trial", batches={"first": ["a", "b", "b", "a"], "second": ["a", "a"]},
                downtime_minor_per_minute=10, export_step=True,
                offers={"common": offer({"Test-1": 70}), "split": offer({"One": 20, "Two": 50})})


def rank(data):
    groups = {k: dict(products=items, status="trial_candidate")
              for k, items in (("Test-1", ["a", "b"]), ("One", ["a"]), ("Two", ["b"]))}
    return assess(JawCampaign(**data), groups, [["Test-1"], ["One", "Two"]])


def test_schedule_and_downtime():
    study = proposal()
    r = rank(study)
    assert r["offers"]["common"]["total_cost_minor"] == 140
    split = r["offers"]["split"]
    assert split["pair_counts"] == {"One": 2, "Two": 1}
    assert split["changes"] == 2 and split["total_cost_minor"] == 150
    assert r["selection"]["preferred"] == ["common"]
    study["offers"]["common"]["residual_risk"] = 2
    assert rank(study)["selection"]["preferred"] == ["split"]
    study["offers"]["split"]["pair_cost_minor"]["Two"] = None
    assert not rank(study)["selection"]["preferred"]


def test_unpriced_change_and_missing_coverage():
    study = proposal()
    study["downtime_minor_per_minute"] = None
    assert not rank(study)["selection"]["preferred"]
    study["offers"].pop("split")
    result = rank(study)
    assert result["missing"] == [["One", "Two"]]
    assert not result["selection"]["preferred"] and not result["jobs"]


def test_tie_and_later_criteria():
    study = proposal()
    study["offers"]["common"]["pair_cost_minor"]["Test-1"] = 75
    assert rank(study)["selection"]["status"] == "tied"
    study["offers"]["common"]["installation"] = 2
    assert rank(study)["selection"]["preferred"] == ["split"]
    study["offers"]["split"]["manufacturing"] = 2
    assert rank(study)["selection"]["preferred"] == ["common"]


def test_rebuild_pair_sets_and_drawing_quantity(drive):
    args = options()
    args["alternatives"][1]["widths"] = dict(stop_mm=6, step_mm=1)
    family = JawFamily(**args, campaign=proposal())
    result = compare_jaws(family, drive, {"a": box(y=-12.5, width=25), "b": ribbed()["case"]})
    c = result["campaign"]
    assert c["offers"]["common"]["status"] == "geometry_held"
    assert c["selection"]["preferred"] == ["split"]
    group = result["groups"][-1]
    assert len(group["width_trials"]) == 3
    assert group["parameters"]["LandW"] == 5
    assert group["width_trials"][-1]["status"] != "trial_candidate"
    assert [j["drawing"]["title_block"]["Quantity"] for j in c["jobs"]] == ["4", "2"]
    assert len({j["part"]["name"] for j in c["jobs"]}) == 2
    for job in c["jobs"]:
        no = job["part"]["part_no"]
        proof = c["proofs"][no]
        assert job["part"]["name"] == job["drawing"]["model"] == proof["model"]
        assert proof["independent_layout"]["matched"] and proof["inverse_same_solid"]
        assert sha256(base64.b64decode(proof["step_base64"])).hexdigest() == proof["sha256"]
        assert result["trials"][no]["trial"]["part"]["name"] == "StepJaw"
        assert result["trials"][no]["trial"]["drawing"]["title_block"]["Quantity"] == "2"
        assert proof["remount"]["fit"]["seated"]
        assert not proof["remount"]["pickup"]["issues"]
    assert not c["motion_authorized"] and not c["production_release"]


def test_same_design_is_flagged_without_merging_station_counts(drive):
    args = options()
    args["alternatives"][1].pop("land")
    r = compare_jaws(JawFamily(**args, campaign=proposal()), drive, dict(a=box(), b=box()))
    c = r["campaign"]
    assert c["same_part_specs"] == [["Test-1", "One", "Two"]]
    assert c["proofs"]["Test-1"]["quantity"] == 4


def test_remount_catches_shift_and_wrong_source(drive):
    from cadmcp.jaw_campaign import _remount
    from cadmcp.jaw_fit import _expected_finger

    products = dict(a=box(), b=box())
    result = compare_jaws(JawFamily(**options()), drive, products)
    item = result["trials"]["Test-1"]
    part = item["trial"]["part"]
    body = _expected_finger(part["parameters"])
    plus = item["trial"]["assembly"]["components"][2]
    plus["place"]["offset"][1] += .1
    with pytest.raises(ValueError, match="fit"):
        _remount(item, body, drive, products)
    plus["source"] = "part:Other"
    with pytest.raises(ValueError, match="reference"):
        _remount(item, body, drive, products)


@pytest.mark.parametrize("change", ["product", "empty", "partial", "unknown", "duplicate", "step", "wide"])
def test_campaign_binding(change):
    args = options()
    s = proposal()
    if change == "product":
        s["batches"]["first"].append("other")
    if change == "empty":
        s["batches"]["first"] = []
    if change == "partial":
        del s["offers"]["split"]["pair_cost_minor"]["Two"]
    if change == "unknown":
        s["offers"]["common"]["pair_cost_minor"] = {"Unknown": 10}
    if change == "duplicate":
        s["offers"]["copy"] = s["offers"]["common"]
    if change in ("step", "wide"):
        args["alternatives"][1]["widths"] = dict(stop_mm=4.55 if change == "step" else 12, step_mm=.1)
    with pytest.raises(ValidationError):
        JawFamily(**args, campaign=s)
