"""A fixture can seat a product but still block a loaded translation."""
from hashlib import sha256
import base64

import pytest
from pydantic import ValidationError

from cadmcp.ir.assembly_resolve import identity, matmul, rotate_xyz, translate
from test_jaw_campaign import proposal
from test_jaw_fit import drive  # noqa: F401
from test_jaw_pickup import box
from test_jaw_route import route


def target(pose, datum=(0, 0, 0)):
    return dict(basis="registered end", drive_from_product_mm=pose, datum_mm=datum)


def scene(_):
    return {"stop": box(0, 0, 0, 2, 2, 2)}, None
