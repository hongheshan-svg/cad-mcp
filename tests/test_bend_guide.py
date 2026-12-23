"""Coverage of closed motion intervals is independent of the contact samples."""
import pytest
from pydantic import ValidationError

pytest.importorskip("OCP")

from test_trial_feed_seat import scene
