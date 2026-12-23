"""Do not mistake a drive opening for fastener extraction or supersede original documents."""
import base64
import hashlib
import json
import math

import pytest

pytest.importorskip("OCP")

from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_pair import _write_step
