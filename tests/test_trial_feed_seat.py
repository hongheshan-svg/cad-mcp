import base64
import hashlib
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from cadmcp.errors import CadError
from cadmcp.ir.assembly_resolve import identity
from cadmcp.learn.channel_export import _solid
from cadmcp.learn.slot_bridge import _box
from cadmcp.policy import Policy

pytest.importorskip("OCP")
from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse


def scene():
    cap = _solid(BRepAlgoAPI_Fuse(_box(0, 3, -12, 12, -20, 20), _box(-1.5, .5, -10, 10, -16, 16)).Shape())
    parts = dict(old=_box(-3, -1.6, -20, 20, -20, 20), rear=_box(.2, 2, -2, 2, -28.1, -20.1),
                 following=_box(.2, 2, -2, 2, -36.1, -28.1), track=_box(1, 2, 18, 24, -70, -30))
    return cap, parts
