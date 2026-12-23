import asyncio
import math

import pytest

from cadmcp.ir.assembly_resolve import identity, rotate_xyz, translate
from cadmcp.port_seat import PortSeat
from test_guide_travel import box
from test_module_board import _write

pytest.importorskip("OCP")
