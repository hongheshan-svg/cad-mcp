"""Two radial fits, a retaining screw and a separate, untrusted reference."""
import hashlib
import json

import pytest



def option(length=12, screw=16, depth=None, diameter=None):
    return dict(length_mm=length, head_depth_mm=depth, diameter_mm=diameter, screw_length_mm=screw)
