"""Common pull yoke and two round stops, with synthetic loads and geometry."""
import json
import math

from pydantic import ValidationError
import pytest

from cadmcp.feed_index import FeedIndex


def fixture():
    shape = dict(file="fixture.step", basis="synthetic", sha256="a"*64,
                 drive_from_proxy_mm=[[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]])
    pin = dict(diameter_mm=2, half_pitch_mm=3.4, z_mm=3.55)
    idx = FeedIndex(platform=shape, stop=shape, sensor=shape, basis="test",
                    stop_shift_mm=0, sensor_shift_mm=0, pins=[pin], pin_tip_x_mm=0,
                    pin_length_mm=10, retract_mm=4, pin_error_mm=.1, running_gap_mm=.12,
                    max_follow_mm=.65, axial_error_mm=.1, refill_pitch_mm=20, advances_mm=[2])
    gate = dict(pin=pin, insertion_gaps_mm={"Rear": math.hypot(2.4, 3.55)-4.1, "Product": 1},
                probe_overlap_mm3={"PinL": .1, "PinR": .1}, issues=[])
    return idx, gate
