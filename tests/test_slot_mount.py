import pytest

from cadmcp.ir.assembly_resolve import translate, rotate_xyz
from cadmcp.slot_mount import SlotMount, screen_mount


def rim(name, y, z=-35, x=0):
    return dict(name=name, contact_mm=[x, y, z], back_mm=[x-3, y, z], axis=[1, 0, 0], radius_mm=2.2)


def request(*rims, **kwargs):
    data = dict(basis="saved reference", reference_sha256="a"*64, reference_configuration="default",
                reference_to_assembly_mm=translate(0, 0, 0), plate_to_assembly_mm=translate(0, 0, 0),
                travel_direction_plate=[0, 1, 0], trial_rod_diameter_mm=4, rims=rims)
    return SlotMount(**{**data, **kwargs})


def slot(y, z=-35):
    return dict(width_mm=4.5, center_mm=[1.5, y, z], openings=[
        dict(center_mm=[x, y, z], end_centers_mm=[[x, y-9, z], [x, y+9, z]]) for x in (3, 0)])


def test_common_motion():
    check = screen_mount([slot(80), slot(127.5), slot(80, 35)],
                         request(rim("a", 81.5), rim("b", 127.5)))
    assert not check["issues"] and not check["production_release"]
    assert check["slots_without_selected_axis"] == [2]
    assert check["travel"]["interval_mm"] == pytest.approx([-9.25, 7.75])
    rotated = request(rim("a", -80, 35), reference_to_assembly_mm=rotate_xyz(180, 0, 0))
    assert screen_mount([slot(80)], rotated)["travel"]["span_mm"] == pytest.approx(18.5)


@pytest.mark.parametrize("slots,mount,issue", [
    ([slot(80)], request(rim("a", 80, x=1.25)), "no_matching_slot"),
    ([slot(80)], request(rim("a", 80, z=35)), "no_matching_slot"),
    ([slot(80)], request(rim("a", 80, z=-34.7)), "trial_rod_interference"),
    ([slot(80)], request(rim("a", 89.3)), "trial_rod_interference"),
    ([slot(80)], request(rim("a", 80), trial_rod_diameter_mm=4.45), "trial_rod_interference"),
    ([slot(80)]*2, request(rim("a", 80)), "ambiguous_slot"),
    ([slot(80)], request(rim("a", 80), rim("b", 74)), "shared_slot"),
])
def test_no_travel(slots, mount, issue):
    result = screen_mount(slots, mount)
    assert result["travel"] is None and result["issues"] == [issue]


def test_invalid_reference():
    mirror = [list(row) for row in translate(0, 0, 0)]
    mirror[0][0] = -1
    for mount in (request(rim("a", 80), reference_to_assembly_mm=mirror),
                  request(rim("a", 80), rim("a", 74)),
                  request(dict(rim("a", 80), back_mm=[-3, 79, -35])),
                  request(rim("a", 80), travel_direction_plate=[1, 0, 0])):
        with pytest.raises(ValueError):
            screen_mount([slot(80)], mount)


def limits(**kwargs):
    values = dict(basis="hypothetical", required_mm=[-9, 9], rod_diameter_growth_mm=0.03,
                  reference_diameter_loss_mm=0.03, reference_eccentricity_mm=0.03,
                  width_loss_mm=0.07, pitch_loss_mm=0.2, axial_error_mm=0.12,
                  transverse_error_mm=0.08, radial_reserve_mm=0.03)
    return {**values, **kwargs}


def test_bounded_mount_caps_and_offsets():
    result = screen_mount([slot(80), slot(127.5)], request(
        rim("a", 80.35), rim("b", 126.9), limits=limits()))
    assert result["travel"]["zero_feasible"]
    assert result["issues"] == ["mount_limits_review"]
    bounded = result["bounded"]
    assert bounded["interval_mm"] == pytest.approx([-8.33, 8.58])
    assert bounded["issues"] == ["required_travel"]
    a, b = bounded["axes"]
    assert a["reference_margin_mm"] == pytest.approx(.11)
    assert a["lateral_margin_mm"] == pytest.approx(.09)
    assert a["symmetric_pitch_increase_mm"] == pytest.approx(.84)
    assert b["symmetric_pitch_increase_mm"] == pytest.approx(1.34)


def test_limits_contact_and_failure_modes():
    def check(**kwargs):
        return screen_mount([slot(80)], request(rim("a", 80), limits=limits(**kwargs)))["bounded"]

    assert check(required_mm=[-8.93, 8.93])["covers_required"]
    narrow = check(transverse_error_mm=.171)
    assert narrow["issues"] == ["slot_width_or_location"]
    assert narrow["interval_mm"] is None
    assert "symmetric_pitch_increase_mm" not in narrow["axes"][0]
    tight = check(reference_eccentricity_mm=.141, required_mm=[-8, 8])
    assert tight["issues"] == ["reference_clearance"] and tight["interval_mm"] is None
    assert check(axial_error_mm=10)["interval_mm"] is None
    with pytest.raises(ValueError, match="nonpositive"):
        check(pitch_loss_mm=18)
    for invalid in (dict(required_mm=[3, 4]), dict(width_loss_mm=-1), dict(axial_error_mm=True)):
        with pytest.raises(ValueError):
            check(**invalid)
    assert screen_mount([], request(rim("a", 80), limits=limits()))["bounded"] is None
