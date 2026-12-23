"""Separate minimum grip from maximum deflection and check travel before ranking."""
import json
from hashlib import sha256
from types import SimpleNamespace

import pytest

from cadmcp.errors import CadError


def transport(**changes):
    return dict(basis="load bound", pin_density_kg_m3=7850, pin_mass_factor=1.02,
                vertical_m_s2=9.81, contact_span_min_mm=9.95, center_error_mm=.12,
                contact_mismatch_mm=.03, support_setback_mm=1.5, mount_motion_mm=.006) | changes
