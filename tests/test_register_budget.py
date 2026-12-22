import pytest
from pydantic import ValidationError

from cadmcp.errors import CadError
from cadmcp.gateway.service import CadService
from cadmcp.register_budget import RegisterBudget, register_budget
from test_plate_register_pdf import _draft
from test_step_flange import _sample
from test_plate_pdf import sheet
from cadmcp.learn.plate_pdf import compare_text


def _bounds():
    return dict(hub_min_mm=41.94, hub_max_mm=41.96, hub_offset_radial_mm=.02, tip_chamfer_max_mm=.55,
                required_gap_mm=.4, groups=dict(Seats1=dict(max_diameter_mm=6.1, position_radial_mm=.04),
                                                Bores2=dict(max_diameter_mm=4.04, position_radial_mm=.03)))


def test_pdf_only_never_claims_bound(tmp_path):
    draft = _draft(tmp_path)
    draft["source_review"] = compare_text(draft, "plate", sheet("42 -0.04\n-0.06"))
    result = register_budget(draft)
    assert result["diameter_basis"] == "pdf_candidate"
    assert min(s["reference_gap_mm"] for s in result["sites"]) == pytest.approx(.47)
    assert result["minimum_gap_mm"] is None and not result["limiting_sites"]
    assert "groups.Bores2.max_diameter_mm" in result["missing"]
    assert "hub_min_mm" in result["missing"]
    q = _bounds()
    q["hub_min_mm"] = 41.95
    assert "provided_range_excludes_pdf_candidate" in register_budget(draft, q)["issues"]


def test_tip_budget_worst_case_and_missing_station(tmp_path):
    draft = _draft(tmp_path)
    q = _bounds()
    result = register_budget(draft, q)
    assert not result["missing"] and result["minimum_gap_mm"] == pytest.approx(.35)
    assert result["limiting_sites"] == [f"Bores2[{i}]" for i in range(4)]
    assert result["issues"] == ["gap_below_requirement"]
    assert result["sites"][-1]["margin_mm"] == pytest.approx(-.05)
    assert result["sites"][-1]["position_budget_mm"] == pytest.approx(-.02)
    del q["groups"]["Seats1"]
    result = register_budget(draft, q)
    assert result["minimum_gap_mm"] is None
    assert result["sites"][0]["lower_bound_mm"] is None
    assert result["sites"][-1]["lower_bound_mm"] == pytest.approx(.35)
    q["groups"]["Bores2"]["position_radial_mm"] = 1
    assert "possible_contact" in register_budget(draft, q)["issues"]


def test_external_pilot_uses_largest_register_and_drill(tmp_path):
    draft = _draft(tmp_path, False)
    q = dict(hub_min_mm=41.9, hub_max_mm=42.1, hub_offset_radial_mm=.1,
             groups=dict(Seats1=dict(max_diameter_mm=4.2, position_radial_mm=.2)))
    result = register_budget(draft, q)
    assert result["location"] == "root"
    assert result["minimum_gap_mm"] == pytest.approx(.55)
    assert result["missing"] == ["required_gap_mm"]
    assert result["sites"][0]["margin_mm"] is None
    with pytest.raises(ValueError, match="invalid register"):
        register_budget(draft, dict(q, hub_min_mm=30))
    q["tip_chamfer_max_mm"] = 1
    with pytest.raises(ValueError, match="root"):
        register_budget(draft, q)


@pytest.mark.parametrize("invalid", [dict(hub_min_mm=42.1), dict(hub_min_mm=None),
                                    dict(tip_chamfer_max_mm=.4), dict(tip_chamfer_max_mm=4),
                                    dict(groups={"Other": {}}),
                                    dict(groups={"Bores2": {"max_diameter_mm": 3.99}})])
def test_reject_bad_limits(tmp_path, invalid):
    with pytest.raises(ValueError):
        register_budget(_draft(tmp_path), {**_bounds(), **invalid})


@pytest.mark.parametrize("value", [-1, True, "0.05", float("nan"), float("inf")])
def test_require_finite_distances(value):
    with pytest.raises(ValidationError):
        RegisterBudget(hub_offset_radial_mm=value)


def test_draft_service_retains_hold(tmp_path):
    path = tmp_path/"trial.step"
    path.write_bytes(_sample(solid_hub=True)[0])
    svc = CadService.from_config(None, workspace_root=tmp_path)
    args = dict(file=str(path), name="Review", material="Q235")
    original = svc.draft_step_plate(**args)
    assert original["register_clearance"]["minimum_gap_mm"] is None
    current = svc.draft_step_plate(**args, register_budget=RegisterBudget(**_bounds()))
    assert current["status"] == "hold" and not current["production_release"]
    assert current["part"]["features"] == original["part"]["features"]
    assert current["register_clearance"]["minimum_gap_mm"] == pytest.approx(.35)
    with pytest.raises(CadError):
        svc.draft_step_plate(**args, register_budget={"hub_max_mm": 42})
