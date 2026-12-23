import asyncio
import math

import pytest

from cadmcp.feed_buffer import BufferStudy
from cadmcp.gateway import server
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.line_plan import ProcessLine
from test_feed_buffer_sizing import tolerance_trial
from test_module_board import _write
from test_process_line import example
import retired_entries as retired


def setup_rack():
    def option(t, d, price, risk=1):
        return dict(basis="trial", thickness_mm=t, recess_mm=d, risk=risk,
                    total_cost_minor=price, manufacturing=1, installation=1)

    return dict(basis="trial", part_no="P1", assembly_no="A1", material="HDPE", surface_treatment="无",
                stations=["2/9/1", "1/9/1"], grid_mm=1, diameter_tol_mm=.3, position_error_mm=.35,
                depth_tol_mm=.3, thickness_tol_mm=.5, outline_tol_mm=.5, handling_error_mm=.5,
                sliding_clearance_mm=.5, max_play_mm=3, grip_overhang_mm=10, lift_mm=16,
                min_lip_mm=10, min_floor_mm=10, min_web_mm=5, min_edge_mm=5, length_limit_mm=300,
                width_limit_mm=200, overhead_mm=180, bench_limit_g=5000, plate_allowance_g=10,
                blanks=dict(thin=option(22, 12, 10), shallow=option(22, 9, 20), deep=option(30, 16, 10),
                            normal=option(25, 12, 100), cheap=option(25, 12, 50, 2)))


def test_rim_selection_preserves_datum_and_requires_correct_edge(monkeypatch):
    from unittest.mock import Mock

    from cadmcp.adapters.solidworks import hole_note_print
    from cadmcp.adapters.solidworks.executor import OpFailed

    ex, view = Mock(), Mock()
    ex._qi.side_effect = lambda item, kind: item
    ex._k.side_effect = lambda key, default: default
    manager = ex.model.SelectionManager
    rim = dict(center_mm=[0, 0, 12], axis=[0, 0, 1], diameter_mm=40)
    wrong = dict(rim, center_mm=[0, 0, 10])
    monkeypatch.setattr(hole_note_print, "_edge_circle", lambda ex, item: item)
    manager.GetSelectedObjectCount2.return_value = 1
    manager.GetSelectedObjectType3.return_value = 1
    manager.GetSelectedObject6.return_value = rim
    body = Mock()
    body.GetEdges.return_value = [wrong, rim]
    view.ReferencedDocument.GetBodies2.return_value = [body]

    def select(edge, append):
        assert edge == rim and append
        manager.GetSelectedObjectCount2.return_value += 1
        return True

    view.SelectEntity.side_effect = select
    hole_note_print.select_exit_rim(ex, view, "X1", rim, index=2)
    ex.model.ClearSelection2.assert_not_called()
    manager.GetSelectedObject6.assert_called_with(2, -1)
    manager.GetSelectedObject6.return_value = wrong
    with pytest.raises(OpFailed, match="preceding"):
        hole_note_print.select_exit_rim(ex, view, "X1", rim, index=2)
    with pytest.raises(OpFailed, match="could not select"):
        hole_note_print.select_exit_rim(ex, view, "X2", rim, index=3)
