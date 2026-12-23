import pytest
from pydantic import ValidationError



def example():
    base = dict(anchor_x_mm=[0., 31., 57.], near_mm=[-24., 77., 3.], far_mm=[-92., 77., 3.],
                existing_grip_mm=13., bearing_limit_mm=16.)
    return dict(basis="bench", sites=[dict(base, occurrence=k) for k in ("A", "B")],
                plate_no="TR-01", spacer_no="TR-02", material="AL6061-T6", treatment="test", revision="T1",
                body_length_mm=68., axis_to_face_mm=11., hole_pitch_mm=27., axis_to_row_mm=14.,
                valve_clearance_mm=5.5, anchor_clearance_mm=9., spacer_od_mm=15., thickness_mm=8.,
                margin_mm=11., root_radius_mm=16., min_wall_mm=2., screw_lengths_mm=[45., 50., 55.],
                min_engagement_mm=11., max_penetration_mm=16., stack_error_mm=.75)
