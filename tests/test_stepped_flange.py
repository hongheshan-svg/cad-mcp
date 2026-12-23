import asyncio
import base64
import gzip
from hashlib import sha256

import pytest

from cadmcp.adapters.solidworks.compile import compile_drawing, compile_part
from cadmcp.detailing import plan_part_drawing
from cadmcp.errors import CadError
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
