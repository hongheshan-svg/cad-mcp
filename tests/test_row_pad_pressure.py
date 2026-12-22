import math
import random
from types import SimpleNamespace

import pytest

from cadmcp.pad_pressure import PadPressure, pressure_inputs, screen_pressure
from cadmcp.receiver_cycle import TransportLoad, stability
from cadmcp.row_payload import MovingSolid


def sample():
    limit = dict(sha256="a"*64, basis="trial", mean_limit_mpa=.6, usable_area_fraction=.7)
    study = PadPressure(pad_material="steel", basis="trial", normal_factor=1, products={"X": limit})
    rest = SimpleNamespace(pressure=study, pad_diameter_mm=5)
    solid = MovingSolid(sha256="a"*64, material="AL6061", density_upper_kg_m3=2800,
                        volume_allowance_percent=0, basis="trial")
    drive = SimpleNamespace(payload_from_steps=SimpleNamespace(products={"X": solid}))
    return rest, drive, [dict(name="X", sha256="a"*64, volume_mm3=600000, shared=False)]


def test_unequal_reactions_and_diameter_at_fixed_centers():
    inputs = pressure_inputs(*sample())["X"]
    load = TransportLoad(basis="trial", center_error_mm=0, friction_min=.25, factor=1,
                         acceleration_mm_s2=500, stop_acceleration_mm_s2=700)
    ctx = dict(gravity_m_s2=10, pad_error_mm=0, margin_mm=1)
    pads = [(0, 0), (50, 0), (0, 50)]
    support = stability(load, ctx, pads, (10, 15, 12), 0)
    out = screen_pressure(inputs, load, ctx, pads, support)
    assert [p["gravity_share"] for p in out["pads"]] == pytest.approx([.5, .2, .3])
    # A naive equal split passes but the most heavily loaded pad fails.
    assert 16.8/(3*math.pi*6.25*.7) < .6 < out["peak_mean_upper_mpa"]
    assert out["issues"] == ["pad_mean_pressure"]
    assert out["required_diameter_mm"] == pytest.approx(2*math.sqrt(16.8*.5168/(math.pi*.7*.6)))
    seated = screen_pressure(inputs, load, ctx, pads, support, seated=True, areas=[15, 30, 30])
    assert seated["peak_mean_upper_mpa"] == pytest.approx(16.8*.5/10.5)
    assert list(seated["pads"][0]["cases"]) == ["gravity"]
    for bad in ([1, 2], [0, 1, 1], [math.nan, 1, 1]):
        with pytest.raises(ValueError, match="areas"):
            screen_pressure(inputs, load, ctx, pads, support, areas=bad)


def test_independent_errors_bound_reactions_in_both_directions():
    inputs = pressure_inputs(*sample())["X"]
    spec = TransportLoad(basis="trial", center_error_mm=.4, friction_min=.4, factor=1.4,
                         acceleration_mm_s2=450, stop_acceleration_mm_s2=750)
    ctx = dict(gravity_m_s2=10, pad_error_mm=.3, margin_mm=1.5)
    pads = [(-6, 31), (34, -9), (-23, -17)]
    support = stability(spec, ctx, pads, (0, 0, 26), 0)
    out = screen_pressure(inputs, spec, ctx, pads, support)
    assert out["status"] == "screened" and not out["stress_verified"]
    rng = random.Random(91)

    def move(x, y, r):
        t = rng.uniform(0, math.tau)
        return x+r*math.cos(t), y+r*math.sin(t)

    for sign in (-1, 1):
        for _ in range(300):
            (a, b), (c, d), (e, f) = [move(x, y, .3) for x, y in pads]
            x, y = move(0, sign*26*1.4*750/10000, .4)
            det = (a-e)*(d-f)-(b-f)*(c-e)
            u = ((x-e)*(d-f)-(y-f)*(c-e))/det
            v = ((y-f)*(a-e)-(x-e)*(b-f))/det
            for row, share in zip(out["pads"], (u, v, 1-u-v), strict=True):
                bounds = row["cases"]["stop"]
                assert bounds["share_lower"] <= share <= bounds["share_upper"]


def test_pressure_requires_matching_individual_step_and_mass():
    rest, drive, measured = sample()
    for change in [dict(name="Y"), dict(shared=True), dict(sha256="b"*64)]:
        with pytest.raises(ValueError, match="pad pressure"):
            pressure_inputs(rest, drive, [dict(measured[0], **change)])
    drive.payload_from_steps.products["X"].sha256 = "c"*64
    with pytest.raises(ValueError, match="payload evidence"):
        pressure_inputs(rest, drive, measured)
