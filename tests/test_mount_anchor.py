import math

import pytest
from pydantic import ValidationError

from test_inline_mount import example


def trial():
    q = example()
    q["strip"] = dict(basis="plane", width_mm=19., end_mm=9.5, bevel_mm=2.,
                      placement_error_mm=.15, flat_width_mm=16., flat_end_mm=10., plate_bore_mm=10.)
    q["anchor"] = dict(basis="fixture", major_mm=8., seat_bore_mm=9., head_land_od_mm=14.,
                       head_envelope_mm=15.1, radial_loss_mm=.15, grip_error_mm=.35,
                       thread_depth_mm=18., thread_error_mm=.3, pilot_depth_mm=22., pilot_error_mm=.3,
                       tap_entry_loss_mm=1., tap_end_loss_mm=1.2, min_overlap_mm=8., min_bottom_mm=.8,
                       max_compression_N=1800., options=[
                           dict(code=f"B{length:g}", length_mm=length, length_error_mm=.4,
                                full_start_mm=8., tip_loss_mm=1.25, root_mm=9.2)
                           for length in q["screw_lengths_mm"]])
    return q
