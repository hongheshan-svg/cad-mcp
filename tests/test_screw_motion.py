import asyncio
import math

import pytest

from cadmcp.changeset import _sha256
from cadmcp.ir.assembly_resolve import identity
from cadmcp.learn.bench_export import _roundtrip
from test_guide_travel import box
