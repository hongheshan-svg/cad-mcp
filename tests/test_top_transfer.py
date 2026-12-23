"""Loaded trials must restore both frames and bound the whole turn."""
from copy import deepcopy
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from cadmcp.ir.assembly_resolve import identity, matmul, rotate_xyz, same_frame, translate
from cadmcp.pivot_sweep import transform
from test_jaw_pickup import box


def setup(**kw):
    return dict(basis="registered", receiver="base", stop_above_mm=2, levels_mm=[3, 6],
                resolution_mm=.005) | kw
