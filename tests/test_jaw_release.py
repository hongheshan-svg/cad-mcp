"""The slot trial must include both sliders and retain independent seating evidence."""
import base64
from copy import deepcopy
from hashlib import sha256

import pytest
from pydantic import ValidationError

from cadmcp.ir.assembly_resolve import identity
from test_jaw_fit import drive  # noqa: F401
from test_jaw_pickup import box
