import math

import pytest

from test_mount_anchor import trial


def example(**changes):
    return dict(dict(basis="fixture", mount=trial(), trial_no="TEST-SLOT", pivot_mm=[25., 48.],
                     outlet_mm=[6., 77., 3.], half_angle_deg=6.,
                     shank_max_mm=5., valve_bore_min_mm=5.4, position_loss_mm=.1, gap_mm=.06,
                     widths_mm=[5.6, 6.2, 6.8, 7.4], width_error_mm=.06, length_error_mm=.06,
                     pitch_step_mm=.2, outline_step_mm=.5, wall_mm=3., washer_land_min_mm=12.8,
                     washer_od_max_mm=13., lip_mm=2.3, arm_width_limit_mm=64., arm_height_limit_mm=125.), **changes)
