"""Real geometry for plate seating, intermediate obstacles, sequence and recovery."""
import base64
import hashlib

import pytest

pytest.importorskip("OCP")
from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_pair import _write_step
from test_pivot_bore import blank, cut
