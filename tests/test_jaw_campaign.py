import base64
from hashlib import sha256

import pytest
from pydantic import ValidationError

from test_jaw_fit import drive  # noqa: F401
from test_jaw_land import ribbed
from test_jaw_pickup import box


def offer(costs, risk=1):
    return dict(basis="trial", pair_cost_minor=costs, change_minutes=3, residual_risk=risk,
                manufacturing=1, installation=1)


def proposal():
    return dict(basis="trial", batches={"first": ["a", "b", "b", "a"], "second": ["a", "a"]},
                downtime_minor_per_minute=10, export_step=True,
                offers={"common": offer({"Test-1": 70}), "split": offer({"One": 20, "Two": 50})})
