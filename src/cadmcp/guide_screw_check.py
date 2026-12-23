"""Reconcile a four-screw smooth-envelope guide trial with one saved observation."""
from __future__ import annotations


from pydantic import Field

from .drawing_delivery import Digest, Label
from .ir.common import Strict


class RouteExport(Strict):
    """One independently recorded native-to-STEP export in the part's local frame."""
    native: str = Field(min_length=1, max_length=2048)
    native_sha256: Digest
    configuration: Label
    step: str = Field(min_length=1, max_length=2048)
    sha256: Digest
