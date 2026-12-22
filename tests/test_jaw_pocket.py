"""The two measured exterior removals must match their independent cut envelopes."""
from hashlib import sha256
import json

import pytest

from cadmcp.learn import jaw_pocket
from cadmcp.learn.channel_export import _solid
from cadmcp.learn.jaw_pocket import pocket_trial
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_change import _cut_shape, _difference
from cadmcp.learn.step_pair import _read, _volume

pytest.importorskip("OCP")

LEFT = ((1, 6, 1), (3, 9, 3))
RIGHT = ((7, 6, 1), (9, 9, 3))


@pytest.fixture
def carrier():
    return _box(0, 10, 0, 8, 0, 4)


def test_equal_notches_from_positive_y_keep_input_order_and_the_original(carrier):
    saved, raw, proof = pocket_trial(carrier, [RIGHT, LEFT])
    assert proof["passed"] and proof["solid_count"] == 1
    assert proof["sha256"] == sha256(raw).hexdigest() and 0 < len(raw) <= 8 << 20
    assert proof["original_mm3"] == pytest.approx(320) and _volume(carrier) == pytest.approx(320)
    assert proof["volume_mm3"] == pytest.approx(304) and proof["removed_mm3"] == pytest.approx(16)
    assert _difference(_read(raw), saved)["same_solid"]
    assert not any(proof[k] for k in ("native_verified", "motion_authorized", "production_release"))
    json.dumps(proof, allow_nan=False)
    for x, row in zip((8., 2.), proof["pockets"], strict=True):
        assert row["connected"] and row["same_solid"]
        assert row["removed_mm3"] == pytest.approx(8)
        assert row["exterior_area_mm2"] == pytest.approx(4)
        assert row["centroid_mm"] == pytest.approx([x, 7, 2])


def test_recessed_exterior_and_other_opening_directions(carrier):
    stock = _solid(_cut_shape(carrier, _box(1, 5, 5, 9, -1, 5)))
    # The first box is inside the overall bounds but cuts the recessed face.
    _, _, proof = pocket_trial(stock, [((2, 4, 1), (4, 6, 3)), ((8, 1, -2), (9, 2, 1))])
    assert proof["removed_mm3"] == pytest.approx(5)
    assert [p["exterior_area_mm2"] for p in proof["pockets"]] == pytest.approx([4, 1])


@pytest.mark.parametrize("boxes", [
    [LEFT], [LEFT, LEFT], [LEFT, ((3, 6, 1), (4, 9, 3))],
    [LEFT, ((4, 1, 1), (4, 3, 2))], [LEFT, ((5, 1, 1), (float("inf"), 3, 2))],
    [LEFT, ((4, 1, 1), (6, 3, 2))],  # closed internal cavity
    [LEFT, ((11, 1, 1), (12, 3, 2))],  # misses
    [LEFT, ((5, -1, -1), (6, 9, 5))],  # splits the carrier
])
def test_bad_boxes_or_disconnected_result_are_rejected(carrier, boxes):
    with pytest.raises(ValueError):
        pocket_trial(carrier, boxes)


def test_internal_void_is_not_an_exterior_opening(carrier):
    shell = _solid(_cut_shape(carrier, _box(4, 6, 2, 4, 1, 3)))
    with pytest.raises(ValueError, match="exterior"):
        pocket_trial(shell, [((5, 2.5, 1.5), (7, 3.5, 2.5)), LEFT])


def test_one_tool_cannot_remove_two_disconnected_chips(carrier):
    fork = _solid(_cut_shape(carrier, _box(4, 6, 3, 9, -1, 5)))
    with pytest.raises(ValueError, match="split"):
        pocket_trial(fork, [((2, 6, 1), (8, 9, 3)), ((1, -1, 1), (2, 1, 3))])


def test_equal_volume_shifted_cut_detected_independently_of_roundtrip(carrier, monkeypatch):
    def wrong_cut(shape, tool):
        return _cut_shape(shape, _box(1.1, 3.1, 6, 9, 1, 3) if shape is carrier else tool)

    monkeypatch.setattr(jaw_pocket, "_cut_shape", wrong_cut)
    with pytest.raises(ValueError, match="incomplete cut"):
        pocket_trial(carrier, [LEFT, RIGHT])


def test_reopened_bytes_are_checked_even_if_exporter_returns_original_shape(carrier, monkeypatch):
    _, altered, _ = pocket_trial(carrier, [LEFT, ((7, 6, .5), (9, 9, 2.5))])

    def wrong_step(models, *, max_bytes):
        assert max_bytes == 8 << 20
        return models, altered

    monkeypatch.setattr(jaw_pocket, "_roundtrip", wrong_step)
    with pytest.raises(ValueError, match="readback"):
        pocket_trial(carrier, [LEFT, RIGHT])
