"""A locating journal is a complete solid below a concentric shoulder."""
import json

import pytest

from cadmcp.ir.assembly_resolve import rotate_xyz
from cadmcp.learn.channel_export import _solid
from cadmcp.learn.port_body import _cut, _turned
from cadmcp.learn.register_tip import measure_tip
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_pair import _mounted, _read, _write_step

pytest.importorskip("OCP")
from cadmcp.learn.step_access import _cylinder


def pin(profile=None):
    return _solid(_turned((3., 6., 0.), (0., 0., 1.),
                          profile or [(-1, 3.5), (-.5, 4), (4, 4), (4, 7), (9, 7), (9, 5), (14, 5)]))


def test_local_features_of_round_pin_and_two_step_shank():
    result = measure_tip(_read(_write_step(pin())))
    json.dumps(result, allow_nan=False)
    assert result["center_mm"] == pytest.approx([3., 6.])
    assert result["end_z_mm"] == pytest.approx(-1.)
    assert result["diameter_mm"] == 8. and result["end_diameter_mm"] == pytest.approx(7.)
    assert result["straight_start_z_mm"] == -.5 and result["shoulder_z_mm"] == 4.
    assert result["projection_mm"] == 5. and result["straight_length_mm"] == 4.5
    assert result["shoulder_diameter_mm"] == result["shoulder_outer_diameter_mm"] == pytest.approx(14.)
    assert result["shoulder_flats"] == 0


def test_wrench_flats_are_not_the_corner_diameter():
    part = pin()
    for stock in (_box(-10, -3.5, -10, 20, 3, 11), _box(9.5, 15, -10, 20, 3, 11),
                  _box(-10, 15, -10, -.5, 3, 11), _box(-10, 15, 12.5, 20, 3, 11)):
        part = _cut(part, stock)
    result = measure_tip(_read(_write_step(part)))
    assert result["shoulder_flats"] == 4
    assert result["shoulder_outer_diameter_mm"] == pytest.approx(14.)
    assert result["shoulder_diameter_mm"] == pytest.approx(13.)
    assert result["shoulder_area_mm2"] == pytest.approx(96.69330255)


@pytest.mark.parametrize("defect", ["flat", "nick", "chipped_bevel", "cavity", "blind_from_top", "drilled_end",
                                    "asymmetric", "wrong_axis", "offset_stem", "tilt", "no_chamfer", "stepped_end"])
def test_incomplete_or_noncoaxial_geometry_is_not_a_solid_tip(defect):
    part = pin()
    if defect == "flat":
        part = _cut(part, _box(6.8, 12, 3, 9, -2, 4))
    elif defect == "nick":
        part = _cut(part, _box(6.9, 8, 5.9, 6.1, 2.2, 2.3))
    elif defect == "chipped_bevel":
        part = _cut(part, _box(6.6, 8, 5.95, 6.05, -.8, -.7))
    elif defect == "cavity":
        part = _cut(part, _box(2.9, 3.1, 6, 6.2, 1, 3))
    elif defect == "blind_from_top":
        part = _cut(part, _cylinder((3, 6, 0), (0, 0, 1), .5, 1, 15))
    elif defect == "drilled_end":
        part = _cut(part, _cylinder((3, 6, 0), (0, 0, 1), .2, -2, 1))
    elif defect == "asymmetric":
        part = _cut(part, _box(9.5, 11, -10, 20, 3, 11))
    elif defect == "wrong_axis":
        # A new circular shoulder slightly off axis. No flat or edge on the journal.
        envelope = _box(-7, 12, -3, 15, 3, 10)
        part = _cut(part, _cut(envelope, _cylinder((3.1, 6, 0), (0, 0, 1), 6.7, 2, 11)))
    elif defect == "offset_stem":
        envelope = _box(-7, 12, -3, 15, 9, 16)
        part = _cut(part, _cut(envelope, _cylinder((3.1, 6, 0), (0, 0, 1), 4.7, 8, 18)))
    elif defect == "tilt":
        part = _mounted(part, rotate_xyz(1., 0., 0.)[:3])
    elif defect == "no_chamfer":
        part = pin([(-1, 4), (4, 4), (4, 7), (9, 7)])
    elif defect == "stepped_end":
        part = pin([(-1, 3.5), (-.8, 3.8), (-.5, 4), (4, 4), (4, 7), (9, 7)])
    with pytest.raises(ValueError):
        measure_tip(part)
