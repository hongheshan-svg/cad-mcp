import pytest

from cadmcp.drawing_review import pending_native_drawings
from cadmcp.errors import CadError
from cadmcp.gateway.service import CadService
from test_hole_frame import _plan, _sheet


@pytest.mark.parametrize("y,status", [(100.2, "view_edge_conflict"), (104, "clear")])
def test_horizontal_leader_and_actual_view_edge(tmp_path, y, status):
    from cadmcp.detailing import ViewPlan

    pdf = _sheet(tmp_path, (50, y, "2XD11 T"), lines=[(40, 100, 140, 100), (49, y-.5, 68, y-.5)])
    plan = _plan((50, y))
    plan.views = [ViewPlan("top", 1, (100, 50), (90, 75))]
    plan.dims[0].view = "top"
    plan.dims[0].extra["label"]["dir"] = 1
    inspection = {}
    CadService._check_hole_frame(pdf, plan, inspection, review=True)
    row, = inspection["through_hole_frame_checks"]
    assert row["frame_gap_mm"] > 0 and row["status"] == status
    edge = row["view_edge"]
    assert edge["side"] == "top" and edge["edge_y_mm"] == pytest.approx(100)
    assert edge["shoulder_gap_mm"] == pytest.approx(abs(y-.5-100), abs=.001)
    targets = inspection["through_hole_frame_targets"]
    if status == "view_edge_conflict":
        with pytest.raises(CadError, match="printed view edge"):
            CadService._check_hole_frame(pdf, None, {}, targets=targets)
    else:
        CadService._check_hole_frame(pdf, None, {}, targets=targets)
    # A short unrelated line at the planned height is not an actual view edge.
    missing = _sheet(tmp_path, (50, y, "2XD11 T"), lines=[(43, 100, 69, 100)])
    replay = {}
    CadService._check_hole_frame(missing, None, replay, targets=targets, review=True)
    assert "view_edge" not in replay["through_hole_frame_checks"][0]


@pytest.mark.parametrize("x,status", [(19, "outside_frame"), (47, "clear"), (100, "unmeasured")])
def test_printed_frame_is_measured_and_unknown_is_pending(tmp_path, x, status):
    pdf = _sheet(tmp_path, (x, 92, "3X", "angled"), (x + 6, 86, "9 T", "angled"))
    plan = _plan((x + 5 if x != 100 else 33, 86), diameter=9, count=3)
    inspection = {"status": "verified"}
    CadService._check_hole_frame(pdf, plan, inspection, review=True)
    assert inspection["through_hole_frame_checks"][0]["status"] == status
    item = dict(name="Trial", file="Trial.SLDDRW", basis="specification", native={"status": "verified"}, pdf=inspection)
    assert bool(pending_native_drawings([item])) == (status != "clear")
    if status == "outside_frame":
        with pytest.raises(CadError, match="outside the printed frame"):
            CadService._check_hole_frame(pdf, plan, {})
    else:
        CadService._check_hole_frame(pdf, plan, {})
