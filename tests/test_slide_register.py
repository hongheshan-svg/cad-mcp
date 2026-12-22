"""A tangential slide cannot compensate for an undersized bore or an unsafe mounting offset."""
import base64
import hashlib
import json
import math

import pytest

pytest.importorskip("OCP")
from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.port_body import _cut
from cadmcp.learn.slide_register import fit_slide_register
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_access import _cylinder
from cadmcp.learn.step_pair import _read, _write_step
from cadmcp.learn.register_tip import measure_tip
from cadmcp.slide_register import SlideRegister, mount_window, pin_window
from test_register_tip import pin


@pytest.fixture(scope="module")
def fixture():
    return make_register_fixture()


def make_register_fixture():
    # Origin of the slide pin is (3, 6). Both screw holes lie behind the ledge.
    z = (0., 0., 1.)
    guide = _box(-45, 45, -40, -6, -9, 9)
    frame = _cut(_box(-38, 38, -26, 22, -23, -3), _box(-39, 39, -27, -6.06, -9, 0))
    frame = _cut(frame, _box(-25, 25, -5, 23, -20, 0))
    centers = [(-30., -16.), (30., -16.)]
    for x, y in centers:
        guide = _cut(guide, _cylinder((x, y, 0.), z, 2.5, -10, 6))
        frame = _cut(frame, _cylinder((x, y, 0.), z, 3.3, -24, -8))
        frame = _cut(frame, _cylinder((x, y, 0.), z, 5.5, -24, -17))
    slide = _cut(_box(-6, 12, -3, 15, -17, 3), _box(-2, 8, -4, 16, -2, 4))
    block = _cut(_box(-2, 8, 0, 12, -2, 3), _cylinder((3, 6, 0.), z, 4, -3, 4))
    blobs = {k: _write_step(s) for k, s in dict(guide=guide, frame=frame, slide=slide,
                                                block=block, pin=pin()).items()}
    refs = {k: dict(part=dict(file=k, sha256=hashlib.sha256(b).hexdigest()), pose=translate(0., 0., 0.))
            for k, b in blobs.items()}
    return blobs, dict(**refs, basis="test", mount_centers_mm=centers, shank_mm=6, head_mm=10,
                       mount_error_mm=.05, min_gap_mm=.05, grid_mm=.01, min_support_mm2=700,
                       pivot_mm=(3., -42.5), radius_mm=50., half_angle_deg=10., motion_gap_mm=.05,
                       axial_error_mm=.1, min_straight_mm=3., bore_limits_mm=[8., 8.02],
                       pin_options_mm={"nominal": [8., 8.], "loose": [7.92, 7.97], "trial": [7.94, 7.97]},
                       trial_key="trial", eccentricity_mm=.005, min_radial_gap_mm=.005,
                       other_play_mm=.12, max_reversal_deg=.24, include_step=True)


def run(fixture, **options):
    blobs, raw = fixture
    q = SlideRegister.model_validate(raw | options)
    initial = q.model_dump()
    result = fit_slide_register(q, lambda ref: blobs[ref.file])
    assert q.model_dump() == initial
    json.dumps(result, allow_nan=False)
    return result


def test_mount_and_tip_replay_at_limits(fixture):
    result = run(fixture)
    assert not result["issues"]
    assert result["mount"]["original_overlap_mm3"] > 0
    assert result["mount"]["revised_overlap_mm3"] == 0
    assert result["mount"]["window"]["shift_y_mm"] == pytest.approx(.18)
    assert result["travel"]["slide"]["status"] == "clear"
    assert result["travel"]["end_gap_mm"] == pytest.approx(1.68)
    trial = result["trial_pin"]
    tip = measure_tip(_read(base64.b64decode(trial["step_base64"])))
    assert tip["diameter_mm"] == pytest.approx(7.97)
    assert tip["chamfer_radial_mm"] == pytest.approx(.5)
    assert trial["difference"]["removed"]["count"] == 1 and not trial["difference"]["added"]["count"]
    assert set(result["states"]) == {"positive", "negative", "zero"}
    for row in result["states"].values():
        a = math.radians(row["angle_deg"])
        assert row["axis_mm"] == pytest.approx((3-50*math.sin(a), -42.5+50*math.cos(a)))
        assert row["readback"] and row["solid_count"] == 5
        assert hashlib.sha256(base64.b64decode(row["step_base64"])).hexdigest() == row["sha256"]
    assert not any(result[k] for k in ("purchase_authorized", "production_release", "motion_authorized",
                                       "assembly_release", "rework_authorized"))


@pytest.mark.parametrize(("options", "reason"), [
    (dict(trial_key="loose"), "reversal"), (dict(trial_key="nominal"), "radial_fit"),
    (dict(other_play_mm=.3), "reversal"), (dict(mount_error_mm=.12), "no_mount_window"),
    (dict(min_support_mm2=5000), "insufficient_support"), (dict(min_straight_mm=4.), "pin_axial_fit"),
    (dict(radius_mm=53., max_reversal_deg=.3), "block_travel"),
    (dict(half_angle_deg=20., max_reversal_deg=.4), "slide:blocked"),
    (dict(pin_options_mm={"trial": [.5, 7.97]}, max_reversal_deg=10), "chamfer_consumes_tip"),
])
def test_refusal_preserves_diagnostics_and_withholds_geometry(fixture, options, reason):
    r = run(fixture, **options)
    assert reason in r["issues"] and "trial_pin" not in r and "states" not in r


def test_nearby_misaligned_hole_not_a_datum(fixture):
    with pytest.raises(ValueError, match="registered pilot"):
        run(fixture, mount_centers_mm=[(-30., -16.), (30., -16.01)])


def test_floating_block_has_no_verified_floor(fixture):
    _, raw = fixture
    lowered = dict(raw["slide"], pose=translate(0., 0., -.2))
    result = run(fixture, slide=lowered)
    assert "missing_slide_floor" in result["issues"] and "states" not in result


def test_grid_and_reversal_at_interval_edge(fixture):
    q = SlideRegister.model_validate(fixture[1])
    window = mount_window(q, .06, .30, .0001)
    assert window["grid_count"] == 3
    assert window["edge_lower_mm"] == pytest.approx(window["mount_lower_mm"])
    assert pin_window(q, 8., .0001)["candidates"]["loose"]["issues"] == ["reversal"]
    assert pin_window(q, 8., .0001)["candidates"]["trial"]["issues"] == []
    for changes in (dict(pin_options_mm={"trial": [8., 7.]}), dict(trial_key="missing"),
                    dict(mount_centers_mm=[(0., 0.), (0., 1.)])):
        with pytest.raises(ValueError):
            SlideRegister.model_validate(fixture[1] | changes)
