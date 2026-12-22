import math

import anyio
import pytest

from cadmcp.gateway.server import init
from cadmcp.index_cycle import IndexCycle, plan_index_cycle
from cadmcp.rotary_drive import RotaryDrive, plan_rotary_drive
from test_rotary_drive import data, state


def cycle(**changes):
    return dict(dict(load=data(gravity_m_s2=[0, 0, -10]), basis="test", law="cycloidal",
                     angle_rad=math.pi/2, cycle_ms=2019, move_ms=400, step_ms=20, minimum_dwell_ms=1000,
                     additional_inertia_kg_m2=0., other_abs_Nm=0.), **changes)


def option(code="A", **changes):
    return dict(dict(code=code, basis="test only", inertia_kg_m2=1., speed_rad_s=20.,
                     peak_Nm=10., rms_Nm=5., holding_Nm=5., power_W=100.), **changes)


def run(**changes):
    return plan_index_cycle(IndexCycle(**cycle(**changes)))


def test_cycloidal_peaks_are_at_different_phases():
    result = run()
    assert result["status"] == "demand_only" and result["trial_code"] is None
    initial = result["initial"]
    states = []
    for phase in (math.pi/2, 2*math.pi/3, math.pi, 4*math.pi/3, 3*math.pi/2):
        states.append(state(case=str(phase), angle_rad=(phase-math.sin(phase))/4,
                            speed_rad_s=math.pi/2/.4*(1-math.cos(phase)),
                            acceleration_rad_s2=math.pi**2/.4**2*math.sin(phase)))
    cases = plan_rotary_drive(RotaryDrive(**data(gravity_m_s2=[0, 0, -10], states=states)))["cases"]
    assert initial["peak_Nm"] == pytest.approx(cases[0]["drive_Nm"][1])
    assert initial["power_W"] == pytest.approx(cases[1]["mechanical_power_W"][1])
    assert initial["power_W"] == pytest.approx(-cases[3]["mechanical_power_W"][0])
    assert initial["kinetic_energy_J"] == pytest.approx(cases[2]["kinetic_energy_J"][1])
    assert initial["rms_Nm"] == pytest.approx(initial["peak_Nm"]*math.sqrt(.2/2.019))


def test_external_gravity_and_dwell_are_included_in_rms():
    r = run(load=data(), additional_inertia_kg_m2=.03, other_abs_Nm=.5)
    row = r["initial"]
    assert row["holding_Nm"] == pytest.approx(2.5)
    amplitude = .054 * math.pi**2/.4**2
    samples = [2.5 + amplitude*abs(math.sin(math.tau*i/10000)) for i in range(10000)]
    mean_squared = (sum(v*v for v in samples)*.4/10000 + 1.619*2.5**2)/2.019
    assert row["rms_Nm"] == pytest.approx(math.sqrt(mean_squared))


def test_mcp_search_grid_and_cost_after_limits(svc):
    api = init(svc)
    options = [option("infeasible", inertia_kg_m2=.02, total_cost=0),
               option("slow", peak_Nm=.8, holding_Nm=.4, rms_Nm=.5, total_cost=1),
               option("fast", total_cost=2)]

    async def check():
        r = await api.call_tool("cad_plan_index_cycle", {"request": cycle(options=options)})
        return r.structured_content

    result = anyio.run(check)
    assert result["cost_compared"] and result["trial_code"] == "slow" and not result["production_release"]
    assert result["slowest"]["move_ms"] == 1000
    bad, slow, fast = result["options"]
    assert bad["remaining_failures"] == ["inertia_kg_m2"] and bad["trial"] is None
    assert slow["trial"]["move_ms"] == 560 and slow["previous_step_failures"] == ["peak_Nm"]
    assert fast["trial"]["move_ms"] == 400
    options[2]["total_cost"] = None
    assert run(options=options)["trial_code"] == "fast"


@pytest.mark.parametrize("key", ["speed_rad_s", "rms_Nm", "holding_Nm", "power_W"])
def test_independent_constraints(key):
    r = run(options=[option(**{key: .01})], other_abs_Nm=.1)
    assert r["status"] == "conflict" and r["options"][0]["remaining_failures"] == [key]


@pytest.mark.parametrize("changes", [dict(move_ms=401), dict(cycle_ms=1399), dict(step_ms=0),
    dict(angle_rad=0), dict(other_abs_Nm=-1), dict(law="unknown"), dict(load=data(states=[state()])),
    dict(options=[option(), option("a ")]), dict(options=[option(peak_Nm=.1)])])
def test_inconsistent_conditions(changes):
    with pytest.raises(ValueError):
        run(**changes)
