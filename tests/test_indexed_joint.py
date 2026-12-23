import math

import pytest

from test_indexed_mount import example


def hardware(sites=("A", "B")):
    def end(d, h, tool):
        return dict(bearing_min_mm=8.2, relief_max_mm=5.6, diameter_max_mm=d, height_mm=h,
                    height_error_mm=.12, tool_diameter_mm=tool, extra_axial_mm=7.)

    options = {}
    for side in ("plate", "valve"):
        for L in (35, 40, 45):
            options[f"{side}{L}"] = dict(basis="nominal M5 trial only", safety="unknown", residual_risk=1,
                                        head_on=side, length_mm=L, length_error_mm=.25,
                                        first_full_max_mm=12., tip_loss_max_mm=1.)
    return dict(basis="M5 candidate envelopes only, unverified", cost_basis="no quote",
                interface_confirmed=False, thread_confirmed=False, valve_grip_mm=22., valve_grip_error_mm=.25,
                valve_opening_max_mm=5.6, valve_land_min_mm=10., plate_thickness_error_mm=.15, plate_edge_loss_mm=.5,
                washer_thickness_mm=1.2, washer_thickness_error_mm=.12, washer_bore_min_mm=5.3, washer_bore_max_mm=5.5,
                washer_relief_max_mm=5.6, washer_runout_mm=.06, shank_min_mm=4.8, head=end(8.7, 5., 10.),
                nut=end(9.4, 4.7, 14.), nut_thread_loss_mm=.8, min_full_thread_mm=3.2, min_tail_mm=1.2,
                max_tail_mm=5.2, socket_depth_mm=6.2, min_band_mm=.6, tool_gap_mm=.3,
                rooms={s: dict(plate=dict(radial_mm=12., axial_mm=60.), valve=dict(radial_mm=12., axial_mm=60.))
                       for s in sites}, options=options)


def case():
    return example(fastening=hardware())
