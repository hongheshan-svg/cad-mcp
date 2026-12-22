"""Cross-check local turned geometry and actual mounted gauge interfaces."""
import pytest

from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.channel_export import _solid
from cadmcp.learn.pivot_trial import make_trial
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_change import _cut_shape, _difference
from cadmcp.learn.step_pair import _bounds
from cadmcp.learn.translation import _gap
from cadmcp.traverse_trial import _walls

pytest.importorskip("OCP")
from cadmcp.learn.step_access import _cylinder


@pytest.fixture(scope="module")
def base():
    return _solid(_cut_shape(_box(-50, 50, -55, 55, -8, 10),
                             _cylinder((6., -3., 0.), (0., 0., 1.), 20., -10., 12.)))


def trial(base, **changes):
    d = dict(diameter=39.98, length=23., bore=11., counterbore=18., depth=11., chamfer=1.,
             socket_diameter=40.02, socket_depth=6., socket_chamfer=1., socket_outer=62.,
             socket_thickness=18., pilot=8.5, head_diameter=16., head_height=10., shank=10.)
    return make_trial(base, (6., -3.), 10., d | changes)


def test_step_reopen_at_nonzero_pivot_and_asymmetric_ends(base):
    pin, parts = trial(base)
    assert set(parts) == {"Base", "Seat", "Screw", "Pivot"} and parts["Base"] is base
    assert sorted(_walls(pin, 2)) == [(0., 0., 11., 11., 23.), (0., 0., 18., 0., 11.)]
    assert _walls(pin, 2, inner=False) == [(0., 0., 39.98, 1., 22.)]
    saved, _ = _roundtrip(parts)
    assert all(_difference(parts[k], saved[k])["same_solid"] for k in parts)
    assert sorted(_walls(saved["Pivot"], 2)) == [(6., -3., 11., 4., 16.), (6., -3., 18., -7., 4.)]
    assert sorted(_walls(saved["Seat"], 2)) == [(6., -3., 8.5, 16., 28.), (6., -3., 40.02, 11., 16.)]
    assert sorted(_walls(saved["Screw"], 2, inner=False)) == [
        (6., -3., 10., 4., 16.), (6., -3., 16., -6., 4.)]
    assert _bounds(saved["Screw"])[1][2] == pytest.approx(_bounds(saved["Pivot"])[1][2])
    assert _gap(base, saved["Pivot"]) == pytest.approx(.01, abs=1e-6)
    for a, b in (("Base", "Seat"), ("Pivot", "Seat"), ("Screw", "Pivot"), ("Screw", "Seat")):
        assert _gap(saved[a], saved[b]) == pytest.approx(0., abs=1e-6)


def test_actual_interference_in_source_even_if_socket_still_fits(base):
    with pytest.raises(ValueError, match="overlap: Base/Pivot"):
        trial(base, diameter=40.01)


def test_zero_chamfer_does_not_add_a_conical_face(base):
    pin, parts = trial(base, chamfer=0., socket_chamfer=0.)
    assert _walls(pin, 2, inner=False) == [(0., 0., 39.98, 0., 23.)]
    assert (6., -3., 40.02, 10., 16.) in _walls(parts["Seat"], 2)


@pytest.mark.parametrize("change", [
    dict(depth=23.), dict(shank=11.1), dict(head_diameter=11.), dict(head_diameter=18.1),
    dict(socket_depth=18.), dict(socket_chamfer=6.), dict(socket_outer=42.),
    dict(socket_diameter=39.9), dict(chamfer=11.), dict(head_height=float("nan"))
])
def test_reject_invalid_profile_or_assembly_dimensions(base, change):
    with pytest.raises(ValueError):
        trial(base, **change)
