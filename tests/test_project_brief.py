import pytest

from cadmcp.gateway import server
from cadmcp.process_order import ProcessRoute
from inspection_stand import brief
import retired_entries as retired


@pytest.mark.parametrize("value", [True, "5", float("inf"), float("nan")])
def test_reject_nonfinite_or_coerced_length(value):
    with pytest.raises(ValueError):
        brief(height=value)


def test_route_gateway_rejects_reversal_and_missing_station():
    route = ProcessRoute(direction=[1, 0, 0], basis="sample", stations=["A", "B"])
    result = retired.cad_check_process_order(route, {"A": [0, 0, 0], "B": [-1, 0, 0]})
    assert result["ok"] and not result["passed"] and result["issues"][0]["code"] == "out_of_order"
    assert not retired.cad_check_process_order(route, {"B": [1, 0, 0]})["passed"]
