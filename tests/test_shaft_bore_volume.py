"""Coaxial bores remove material once, independently of the feature order."""
import math
from itertools import permutations

import pytest

from cadmcp.errors import CadError
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part


def shaft(bores, **base):
    spec = PartSpec.model_validate({
        "name": "BoreTest", "part_no": "TEST-01", "title": "轴孔体积试算",
        "material": "45#", "material_density_kg_m3": 7850,
        "base": {"type": "shaft", "steps": [{"length": 40, "diameter": 32}],
                 "bores": list(bores), **base},
    })
    return resolve_part(spec)


@pytest.mark.parametrize("side,z", [("start", 0), ("end", 18)])
def test_taper_fillet_reduces_flat_annular_land(side, z):
    spec = PartSpec(
        name="Taper", part_no="Test", title="Test", material="45#",
        parameters={"Tip": 16},
        base=dict(type="shaft", steps=[dict(length=18, diameter=22)],
                  end_tapers=[dict(side=side, length=8, end_diameter="Tip")],
                  bores=[dict(diameter=5.5), dict(diameter=10, side=side, length=8)]),
        features=[dict(feature="fillet", name="Entry", edges="points", size=2,
                       points=[[0, "-Tip/2", z]])])
    resolve_part(spec)
    spec.parameters["Tip"] = 14.5
    with pytest.raises(CadError, match="0.978675"):
        resolve_part(spec)
    # A fillet at the transition to the cylinder is not a tip fillet.
    spec.features[0].points = [(11, 0, 8 if side == "start" else 10)]
    resolve_part(spec)


@pytest.mark.parametrize(("bores", "sections"), [
    ([], []),
    ([{"diameter": 6}], [(6, 40)]),
    ([{"diameter": 6}, {"diameter": 10, "length": 5}], [(10, 5), (6, 35)]),
    ([{"diameter": 6}, {"diameter": 10, "length": 5, "side": "end"}], [(6, 35), (10, 5)]),
    # Two blind bores with a solid web, then two meeting at a shoulder.
    ([{"diameter": 9, "length": 8}, {"diameter": 14, "length": 12, "side": "end"}],
     [(9, 8), (14, 12)]),
    ([{"diameter": 9, "length": 28}, {"diameter": 14, "length": 12, "side": "end"}],
     [(9, 28), (14, 12)]),
    # Equal or smaller nested cuts are fully contained in the larger cut.
    ([{"diameter": 9, "length": 40}, {"diameter": 9, "length": 8},
      {"diameter": 6, "length": 8, "side": "end"}], [(9, 40)]),
    ([{"diameter": 8}, {"diameter": 10, "length": 45}, {"diameter": 18, "length": 4}],
     [(18, 4), (10, 36)]),
    # The old sum of the cuts could even exceed the blank volume.
    ([{"diameter": 28}, {"diameter": 30, "length": 32}], [(30, 32), (28, 8)]),
])
def test_circular_void_sections(bores, sections):
    expected = math.pi / 4 * (32**2 * 40 - sum(d**2 * length for d, length in sections))
    for order in permutations(bores):
        part = shaft(order)
        assert part.volume_mm3 == pytest.approx(expected)
        assert part.mass_kg == pytest.approx(expected * 7850e-9)
        assert [b["d"] for b in part.shaft_bores] == [b["diameter"] for b in order]


def test_opposite_recesses_and_through_bore_cross_outer_step():
    steps = [{"length": 5, "diameter": 30}, {"length": 35, "diameter": 24}]
    bores = [{"diameter": 8}, {"diameter": 16, "length": 9},
             {"diameter": 14, "length": 7, "side": "end"}]
    expected = math.pi / 4 * (5 * (30**2 - 16**2) + 4 * (24**2 - 16**2)
                              + 24 * (24**2 - 8**2) + 7 * (24**2 - 14**2))
    for order in permutations(bores):
        assert shaft(order, steps=steps).volume_mm3 == pytest.approx(expected)


@pytest.mark.parametrize("side", ["start", "end"])
def test_recess_in_tapered_end_uses_only_annular_extra_cut(side):
    # Sharp profile, before any edge radii or chamfers.
    part = shaft([{"diameter": 5.5}, {"diameter": 10, "length": 8, "side": side}],
                 steps=[{"length": 18, "diameter": 22}],
                 end_tapers=[{"side": side, "length": 8, "end_diameter": 16}])
    straight = 10 * math.pi * (11**2 - 2.75**2)
    tapered = 8 * math.pi * ((11**2 + 11 * 8 + 8**2) / 3 - 5**2)
    assert part.volume_mm3 == pytest.approx(straight + tapered)


def test_reject_overlapping_blind_bores_even_with_a_pilot():
    with pytest.raises(CadError, match="重叠"):
        shaft([{"diameter": 5}, {"diameter": 12, "length": 23},
               {"diameter": 16, "length": 18, "side": "end"}])
