"""A local release does not establish that a whole train can be indexed."""
import pytest

pytest.importorskip("OCP")
from pydantic import ValidationError

from cadmcp.feed_index import FeedIndex, _pin_trial
from cadmcp.learn.slot_bridge import _box
from test_trial_feed_seat import scene


def station():
    work, parts = scene()
    parts.update(platform=_box(-15, -12, -5, 5, -20, 20),
        stop=_box(.1, 2, -3, 3, 20, 21), sensor=_box(.1, 2, 4, 6, 20.05, 21),
        rear=_box(.2, 2, -2, 2, -32.5, -24.5), following=_box(.2, 2, -2, 2, -40.5, -32.5))
    return work, parts
