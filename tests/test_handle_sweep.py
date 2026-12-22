import pytest

from cadmcp.handle_sweep import HandleScene, StationBox, _gaps, _shadow, handle_screen


def box(name, left, right, y=-1, z=-1):
    return StationBox(name=name, low_mm=[left, y, z], high_mm=[right, y+2, z+2])


def screen(boxes, side="from_high_x", sign="+X", **kwargs):
    scene = HandleScene(basis="historic", origin_mm=[0, 0, 0], local_x=sign, boxes=boxes, **kwargs)
    return handle_screen(scene, dict(flat_x_mm=[6, 15], approach=side), dict(axial_overlap_mm=5))


def test_station_axes_and_transient_shadows():
    result = screen([box("plate", -13, -4, z=1), box("fixture", -21, -17.6)], sign="-X")
    assert result["seated"]["open_arcs_deg"] == [[135, 405]]
    assert result["engagement"]["max_open_deg"] == 0
    assert result["max_axis_clear_span_mm"] == pytest.approx(6.6)
    assert result["zero_width"] and result["infinite_ray"] and not result["production_release"]


def test_reverse_and_split():
    result = screen([box("A", 7, 7.2)], side="from_low_x")
    assert result["engagement"]["local_x_mm"] == [1, 15]
    assert result["axis_clear_windows_mm"] == [[6, 7], [12.2, 15]]


def test_angular_merge_wrap_and_boundaries():
    assert _shadow(1, 2, -1, 1) == [(0, 45), (315, 360)]
    assert _gaps([(0, 45), (315, 360), (40, 90), (90, 110)]) == [[110, 315]]
    assert _gaps([(30, 70), (80, 120)]) == [[70, 80], [120, 390]]
    assert _shadow(-1, 0, -1, 1) == [(0, 360)]
    assert _gaps([]) == [[0, 360]]


def test_clearance_and_reach():
    obstacles = [box("plate", 6, 9, z=5)]
    assert screen(obstacles, reach_mm=4)["seated"]["max_open_deg"] == 360
    assert screen(obstacles, reach_mm=4, envelope_radius_mm=1)["seated"]["max_open_deg"] < 360
    assert screen(obstacles, envelope_radius_mm=5)["seated"]["max_open_deg"] == 0


def test_invalid_boxes():
    with pytest.raises(ValueError):
        screen([box("repeat", 1, 5)]*2)
    with pytest.raises(ValueError):
        box("bad", 10, 0)


def test_assembly_caption_and_clearance():
    from types import SimpleNamespace
    from xml.etree import ElementTree

    from cadmcp.spanner_sheet import handle_page

    scene = HandleScene(label="fixture", basis="test", origin_mm=[0, 0, 0], local_x="+X",
                        boxes=[box("plate", 17.6, 21)])
    data = handle_screen(scene, dict(flat_x_mm=[6, 15], approach="from_high_x"), dict(axial_overlap_mm=5))
    page = handle_page(SimpleNamespace(part_no="test"), scene, data, 3, "a"*64)
    ElementTree.fromstring(page)
    assert "fixture" in page and "6.6 mm" in page and "禁止投产" in page


def cone_scene(start=19, end=21, r=3, radius=None):
    obj = StationBox(name="cone", low_mm=[18, -8, -8], high_mm=[21, 8, 8],
                     coaxial_profile=dict(basis="measured", bands=[
                         dict(x_min_mm=start, x_max_mm=end, radius_at_min_mm=r, radius_at_max_mm=1)]))
    return HandleScene(basis="trial", origin_mm=[0, 0, 0], local_x="+X", boxes=[obj],
                       envelope_radius_mm=radius)


def cone_trial(scene):
    return handle_screen(scene, dict(flat_x_mm=[6, 15], approach="from_high_x", across_mm=13),
                         dict(axial_overlap_mm=5))


def test_coaxial_slice_and_bore_are_checked_independently():
    from types import SimpleNamespace
    from cadmcp.handle_sweep import bore_screen

    scene = cone_scene(start=18, r=5.4)
    data = cone_trial(scene)
    assert data["engagement"]["box_only_max_open_deg"] == 0
    assert data["engagement"]["max_open_deg"] == 360
    land = SimpleNamespace(bore="B1", insertion_profile=[SimpleNamespace(start_mm=0, end_mm=11)])
    row = ("B1", "X", 0, 6, 17, 10.3, 10.3)
    tol = SimpleNamespace(bore="B1", diameter_mm=10.3, plus_minus_mm=.06)
    check, = bore_screen(scene, data, land, [row], [tol])
    assert check["min_radial_gap_mm"] == pytest.approx(-.28)
    assert check["insert_axially_separated"] and not check["production_release"]


@pytest.mark.parametrize("values", [dict(start=19), dict(start=18, end=19.5),
                                    dict(start=18, r=6.6), dict(start=18, r=5, radius=1.5)])
def test_incomplete_profile_or_touch_keeps_box(values):
    trial = cone_trial(cone_scene(**values))
    assert trial["engagement"]["max_open_deg"] == 0
    assert not trial["engagement"]["inside_grip"]


def test_profile_must_fit_box():
    with pytest.raises(ValueError, match="outside station box"):
        cone_trial(cone_scene(start=18, r=9))


def test_interpolate_only_over_actual_slab():
    scene = cone_scene(start=18, r=1)
    scene.boxes[0].coaxial_profile.bands[0].radius_at_max_mm = 5.5
    trial = cone_trial(scene)
    assert trial["engagement"]["inside_grip"][0]["max_radius_mm"] == pytest.approx(4)
