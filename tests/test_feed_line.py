"""A single product proxy cannot prove that a full queue fits the inherited tooling."""
import pytest
from pydantic import ValidationError

pytest.importorskip("OCP")

from cadmcp.learn.slot_bridge import _box
from test_feed_index import station
