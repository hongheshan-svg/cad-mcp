import hashlib
import math

import pytest
from pydantic import ValidationError

from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
from cadmcp.learn.seated_rotation import SeatedRotation, check_seated_rotation, inspect_seated_rotation
from cadmcp.learn.step_pair import _bounds, _mounted


def test_gateway_can_register_tools_without_loading_geometry_kernel():
    import subprocess
    import sys
    from pathlib import Path

    code = ("import sys; sys.path.insert(0, sys.argv[1]); sys.modules['OCP'] = None; "
            "from cadmcp.gateway import server; assert callable(server.cad_run)")
    subprocess.run([sys.executable, "-c", code, str(Path(__file__).resolve().parents[1]/"src")],
                   timeout=60, check=True)
