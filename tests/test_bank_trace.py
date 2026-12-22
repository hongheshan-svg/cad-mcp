import itertools

import pytest

from cadmcp.bank_trace import BankTrace, result_budget
from test_station_allocation import cost, route, split


def replay(slots=("OK", "NG", None, "NG", "OK"), *, delay=2600, deadline="unload", active=7,
           routes=None, **kw):
    paths = routes or [route("OK", "abx"), route("NG", "aby")]
    ops = [cost("a", 1900), cost("b", 41800), cost("x", 3100), cost("y", 3100)]
    bank = dict(operation_anchor="b", module_name="测试", count_anchor="count", active=active, basis="trial",
                cases=[dict(name="trial", basis="test", unload_ms=1500, load_ms=2100,
                            return_ms=1300, autonomous_ms=38200)])
    trace = dict(slots=slots, basis="independent result latch", result_delay_ms=delay,
                 guard_ms=400, deadline=deadline)
    return split(ops, paths, bank=bank, trace=trace, reserve_ms=700, **kw)


def test_cycle_time_alone_does_not_guarantee_sorting():
    original = replay()
    assert original["trace"]["selected"]["result_margin_ms"] == 0
    over = replay(delay=2601)
    assert over["pitch_margin_ms"] == 428
    assert over["issues"] == ["result_deadline_missed"]
    t = over["trace"]
    assert t["selected"]["minimum_pitch_ms"] == 6401 and t["minimum_active_at_pitch"] == 8
    assert t["selected"]["late_slots"] == [1, 2, 4, 5]
    assert t["alternative"] == replay(delay=2601, active=8)["trace"]["selected"]
    assert not t["alternative_matches_declared"] and not t["identity_tracking_verified"]
    assert original["request_sha256"] != over["request_sha256"]
    assert not t["production_release"] and t["branch_jobs"] == {"OK": ["x"], "NG": ["y"]}


def test_delayed_branch_bypass_and_guard():
    # The NG route skips the first divergent station. It still needs the decision there.
    out = replay(deadline="branch", delay=9000,
                 separate=[dict(first="x", second="y", basis="separate")])
    t = out["trace"]
    assert t["branch_station"] == 3 and len(t["branch_bypass"]) == 1
    assert t["selected"]["result_margin_ms"] == 0
    assert t["selected"]["pieces"][0]["latch_by_ms"] == 57200
    assert t["selected"]["pieces"][0]["exit_beat"] == 11
    assert not out["issues"]
    assert replay(deadline="branch", delay=9001)["issues"] == ["result_deadline_missed"]


def test_exhaustive_sparse_feed_against_independent_slot_offsets():
    for mid in itertools.product(("OK", None, "NG"), repeat=3):
        slots = (None, "OK", *mid, "NG", "OK", "NG")
        s = replay(slots)["trace"]["selected"]
        assert s["empty_after_drain"] and s["elapsed_ms"] == 108800
        assert s["peak_in_modules"] == max(sum(bool(x) for x in slots[j:j+7]) for j in range(len(slots)))
        for j, event in enumerate(s["events"]):
            assert event["module"] == j % 7+1 and event["beat"] == j+2
            assert event["load_slot"] == (j+1 if j < len(slots) and slots[j] else None)
            assert event["unload_slot"] == (j-6 if j >= 7 and slots[j-7] else None)
        for row in s["pieces"]:
            i = row["slot"]
            assert row["scenario"] == slots[i-1] and row["unload_beat"] == i+8
            assert row["branch_beat"] == row["exit_beat"] == i+9
        assert s["output_counts"] == {k: slots.count(k) for k in ("OK", "NG")}


def test_result_cannot_decide_earlier_or_unrelated_work():
    with pytest.raises(ValueError, match="depend on"):
        replay(routes=[route("OK", "axb"), route("NG", "ayb")])
    with pytest.raises(ValueError, match="depend on"):
        replay(routes=[route("OK", "abx", True), route("NG", "aby")])
    with pytest.raises(ValueError, match="distinct"):
        replay(routes=[route("OK", "abxy"), route("NG", "abxy")])
    for slots in [("OK", None), ("OK", "absent"), ("OK", "NG", None)]:
        with pytest.raises(ValueError, match="slots"):
            replay(slots)
    assert "trace" not in replay(active=6)
    huge = replay(delay=1000000)["trace"]
    assert huge["minimum_active_at_pitch"] > 128 and huge["alternative"] is None


def test_incoming_slot_does_not_overwrite_outgoing_result():
    s = replay(("NG", "OK", None, None, None, None, None, "OK"), deadline="branch")["trace"]["selected"]
    assert s["different_outcome_exchanges"] == [dict(beat=9, module=1, outgoing=1, incoming=8)]
    assert s["pieces"][0]["scenario"] == "NG" and s["pieces"][-1]["scenario"] == "OK"
    assert s["peak_post_unload_records"] == 1


def test_axis_retiming_propagates_result_deadline():
    from test_timed_cylinder import axis

    a = replay(delay=2595, actuators=[axis(occurrence="b")])
    assert a["trace"]["selected"]["result_margin_ms"] == 5
    trial, = a["bank_retiming"]["trials"]
    assert trial["operation_ms"] == 41830 and trial["pitch_margin_ms"] > 0
    assert trial["result_timing"]["result_margin_ms"] == -25
    assert not trial["result_timing"]["within_budget"]


def test_retimed_exchange_cannot_be_repaired_by_more_modules_when_handler_overruns():
    t = BankTrace(slots=["OK","NG"], basis="trial", result_delay_ms=2560, guard_ms=400, deadline="unload")
    assert result_budget(t, 7, 6400, 41800, 1, 5600)["result_margin_ms"] == 40
    row = result_budget(t, 7, 6400, 41847, 1, 5647)
    assert row["result_margin_ms"] == -7 and row["minimum_active_at_pitch"] == 8
    assert result_budget(t, 7, 6400, 41847, 1, 6401)["minimum_active_at_pitch"] is None
