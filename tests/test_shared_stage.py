from itertools import product
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from cadmcp.receiver_cycle import screen_cycle
from cadmcp.row_traverse import RowTraverse, screen_traverse
from cadmcp.shared_stage import Changeover, SharedStage, channel_plan, lot_plan
from test_process_line import call, example


def stage(**changes):
    return dict(dict(basis="trial", name="tester", channels=3, routing="fixed",
                     offset_ms=1000, busy_ms=9000, recovery_ms=1000), **changes)


def _shortest_cycle(assignment):
    return min(i-j for i, c in enumerate(assignment)
               for j in range(i-len(assignment), i) if assignment[j] == c)


def test_fixed_schedule_is_optimal_against_exhaustive_circular_sequences():
    for n in range(1, 8):
        for channels in range(1, min(n, 4)+1):
            best = max(_shortest_cycle((0, *a)) for a in product(range(channels), repeat=n-1))
            result = channel_plan(SharedStage(**stage(channels=channels)), n, 4500, 1500)
            allocation = [x["channel"] for x in result["by_visit"]]
            assert len(allocation) == n and max(allocation) <= channels
            assert _shortest_cycle(allocation) == best == result["achieved_gap_slots"]
            assert result["within_limit"] == (best >= 3)
            assert result["pitch_required_ms"] == (10000+best-1)//best


def test_channel_switching_does_not_reset_at_row_boundary():
    fixed = SharedStage(**stage())
    pooled = SharedStage(**stage(routing="switchable"))
    assert channel_plan(fixed, 4, 4500, 1500)["minimum_channels"] == 4
    check = channel_plan(fixed, 4, 4500, 1500)["closest_reuse"]
    assert check["crosses_round"] and (check["from_station"], check["to_station"]) == (3, 1)
    assert check["free_ms"]-check["next_start_ms"] == 1000
    assert channel_plan(fixed, 2, 4500, 1500)["minimum_channels"] is None
    trial = channel_plan(pooled, 4, 4500, 1500)
    assert trial["continuous_channel_cycle"] == [1, 2, 3] and trial["minimum_channels"] == 3
    assert trial["within_limit"] and trial["slack_ms"] == 3500
    assert channel_plan(fixed, 6, 4500, 1500)["within_limit"]
    assert not channel_plan(fixed, 7, 4500, 1500)["within_limit"]


def test_channel_millisecond_boundary_and_drain():
    fixed = SharedStage(**stage(channels=2, recovery_ms=0))
    assert channel_plan(fixed, 4, 4500, 1500)["slack_ms"] == 0
    assert not channel_plan(fixed.model_copy(update={"recovery_ms": 1}), 4, 4500, 1500)["within_limit"]
    lot = Changeover(basis="trial", pieces=2, crews=2, per_nest_ms=1000, common_ms=2000)
    normal = lot_plan(lot, 3, 4500, 1500, None)
    assert normal["changeover_waves"] == 2 and normal["next_batch_ms"] == 26500
    pooled = SharedStage(**stage(channels=6, recovery_ms=12000, routing="switchable"))
    drained = lot_plan(lot, 3, 4500, 1500, pooled)
    assert drained["last_channel_free_ms"] == 28000 and drained["next_batch_ms"] == 32000


def test_capacity_is_not_monotone_in_nest_count(tmp_path, monkeypatch):
    r = example(tmp_path, monkeypatch)
    s = r["service"]
    s.update(shared_stage=stage(), trial_counts=[4, 5, 6, 7],
             changeover=dict(basis="trial", pieces=5, crews=3, per_nest_ms=1000, common_ms=2000))
    s["cases"][0]["autonomous_ms"] = 14000
    report = call(r)["service"]
    assert report["independent_min_active"] == 4 and report["min_active_for_bounds"] == 6
    trials = {t["active"]: t for t in report["trials"]}
    assert trials[5]["conflicts"] == ["shared_channel"] and "lot" not in trials[5]
    assert trials[6]["lot"]["next_batch_ms"] == 53500 and not trials[7]["within_limit"]
    s["shared_stage"]["channels"] = 2
    assert call(r)["service"]["min_active_for_bounds"] is None
    s["cases"].append(dict(s["cases"][0], name="short", autonomous_ms=9999))
    assert call(r)["error"]["code"] == "SPEC_INVALID"


def test_interleaving_maps_channels_by_actual_visit_and_recalculates_budget():
    axis = RowTraverse(basis="trial", speed_mm_s=250, acceleration_mm_s2=1000, settle_ms=100,
                       usable_stroke_mm=200, end_allowance_mm=10, order="reorder_allowed")
    service = dict(handler_free_ms=5360, load_complete_ms=3600, pitch_limit_ms=6400, process_complete_ms=30800,
                   assumptions=dict(shared_stage=stage(busy_ms=18200)))
    travel = screen_traverse(axis, 35, 6, service)
    assert travel["selected"] == 1
    route = travel["alternatives"][1]
    assert route["pitch_required_ms"] == 6400 and route["slack_ms"] == 0
    assert [x["station"] for x in route["channel"]["by_visit"]] == [1, 3, 5, 6, 4, 2]
    assert route["channel"]["closest_reuse"]["slack_ms"] == 0
    assert route["channel"]["keep_sequential_assignment"]["slack_ms"] == -6400
    assert "shared_channel" in screen_traverse(axis, 35, 6, dict(service, pitch_limit_ms=6399))["issues"]


def test_receiver_cannot_shorten_required_channel_time():
    spec = SimpleNamespace(usable_stroke_mm=50, end_allowance_mm=1, speed_mm_s=100, stop=None,
                           acceleration_mm_s2=500, settle_ms=0, support_ms=0, handover_reset_ms=0,
                           included_unload_ms=0)
    context = dict(unload_base_ms=1000, unload_ms=1000, handler_ms=2000, occupied_ms=3000,
                   count=3, pitch_limit_ms=4500, channel_pitch_ms=4501)
    r = screen_cycle(spec, context, dict(issues=[], loaded_acceleration_mm_s2=500), 2, None)
    assert r["pitch_required_ms"] == 4501 and r["issues"] == ["shared_channel"]


@pytest.mark.parametrize("changes", [dict(channels=True), dict(busy_ms=0), dict(offset_ms=-1),
                                    dict(recovery_ms=.1), dict(routing="automatic")])
def test_reject_invalid_windows(changes):
    with pytest.raises(ValidationError):
        SharedStage(**stage(**changes))
