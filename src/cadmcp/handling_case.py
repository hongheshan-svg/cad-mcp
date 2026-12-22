"""Phase limits for cyclic service of independent modules."""
from typing import Annotated

from pydantic import Field, StrictInt

from .drawing_delivery import Label
from .ir.common import Strict

Duration = Annotated[StrictInt, Field(ge=0, le=86_400_000)]


class HandlingCase(Strict):
    name: Label
    basis: Label
    unload_ms: Duration
    load_ms: Duration
    return_ms: Duration
    autonomous_ms: Duration
