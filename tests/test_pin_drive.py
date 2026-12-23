"""Independent checks for the direct-backed two-jaw pin drive screen."""
import json
from types import SimpleNamespace

import pytest

from test_finger_search import transport


def drive(**edits):
    return dict(basis="test fixture only", closed_limit_mm=22.4, open_limit_mm=25.6,
                stroke_mm=3.6, stroke_unit="symmetric_pair", open_control="positioned",
                open_error_per_jaw_mm=.03, finger_limit_kg=.06, datum_behind_pad_mm=11,
                face_width_mm=8, pitch_mm=12, shank_max_mm=3, radial_error_mm=.08, interface_basis="trial",
                head_diameter_max_mm=5.5, head_projection_mm=3,
                force=dict(basis="hypothetical", unit="per_finger", low_N=5.23, high_N=5.57, min_bar=3.5,
                           max_bar=6.5, projection_limit_mm=132, evidence="bounded")) | edits
