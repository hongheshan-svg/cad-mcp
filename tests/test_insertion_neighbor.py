import hashlib
import math

import pytest

from cadmcp.axial_insertion import InsertionBand
from cadmcp.learn.insertion_neighbor import _swept_od, neighbor_labels, review_neighbor
from cadmcp.learn.step_pair import _volume
from cadmcp.port_shaft import ShaftStep


pytest.importorskip("OCP")


@pytest.fixture
def neighbor(tmp_path):
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from cadmcp.learn.port_body import _turned

    path = tmp_path/"neighbor.step"
    writer = STEPControl_Writer()
    writer.Transfer(_turned((0, 0, 0), (1, 0, 0), [(0, 2), (2, 2)]), STEPControl_AsIs)
    writer.Write(str(path))
    data = path.read_bytes()
    step = ShaftStep(file=str(path), expected_sha256=hashlib.sha256(data).hexdigest(),
                     basis="fixture", origin="reconstruction", offset_mm=(-6, 0, 0), rotate_deg=(0, 0, 0))
    return step, data


PROFILE = [InsertionBand(start_mm=-1, end_mm=0, diameter_mm=4),
           InsertionBand(start_mm=0, end_mm=3, diameter_mm=2)]
SWEEP = dict(x_min_mm=0, x_max_mm=4, from_low_x=dict(status="nominal_land_clear_at_min_bore"),
             from_high_x=dict(status="nominal_interference"))


@pytest.mark.parametrize("shift,area_length", [(0, 7), (-4, 23), (4, 23), (.5, 9)])
def test_swept_volume_has_no_double_count(shift, area_length):
    assert _volume(_swept_od(PROFILE, shift)) == pytest.approx(math.pi*area_length)


def test_order_sensitive_path(neighbor):
    result = review_neighbor(PROFILE, SWEEP, *neighbor)
    assert result["final_envelope_overlap_mm3"] == 0
    assert result["from_low_x"]["swept_envelope_overlap_mm3"] == pytest.approx(8*math.pi)
    assert result["from_low_x"]["fixed_host_status"] == "path_envelope_overlap"
    assert result["from_high_x"]["fixed_host_status"] == "bore_risk"
    assert result["insert_last_candidates"] == []
    assert result["preassembly_trials"] == [dict(insert_into_host="from_low_x",
                                                approach_neighbor="from_high_x",
                                                host_neighbor_path="unchecked")]
    assert "本体路径待核" in list(neighbor_labels(result))[-1]
    assert not result["production_release"]


def test_final_overlap_blocks_both_directions(neighbor):
    step, data = neighbor
    step.offset_mm = (0, 0, 0)
    result = review_neighbor(PROFILE, SWEEP, step, data)
    assert result["final_envelope_overlap_mm3"] == pytest.approx(2*math.pi)
    assert not result["preassembly_trials"] and not result["insert_last_candidates"]
    assert result["from_high_x"]["fixed_host_status"] == "final_envelope_overlap"


def test_off_axis_neighbor_and_digest(neighbor):
    step, data = neighbor
    step.offset_mm = (0, 6, 0)
    result = review_neighbor(PROFILE, SWEEP, step, data)
    assert result["insert_last_candidates"] == ["from_low_x"]
    with pytest.raises(ValueError, match="digest"):
        review_neighbor(PROFILE, SWEEP, step, data+b"x")
