
import pytest
from pydantic import ValidationError

from cadmcp.seat_trial import SeatTrial


def test_contact_needs_cases():
    with pytest.raises(ValidationError, match="requires row load cases"):
        SeatTrial(model="test", basis="test", contact=True)
