import itertools

import pytest

from cadmcp.station import plan_station
from cadmcp.station_input import StationInput, compile_station_input
from test_station_input import setup


def cost(k, ms, resource=None):
    return dict(anchor=k, duration_ms=ms, basis="trial", resources=[resource or k])


def route(name, keys, independent=False):
    return dict(name=name, steps=[dict(id=f"a{i}", anchor=k,
                                      after=[] if independent or not i else [f"a{i-1}"]) for i,k in enumerate(keys)])


def split(operations, routes=None, *, draft=None, cycle="6.4", **options):
    paths = routes or [route("OK", [b["anchor"] for b in operations])]
    request = StationInput(project="P", revision="01", station="S", pages=[1], product_sha256="1"*64,
                           process_sha256="2"*64, snapshot_sha256="3"*64, scenarios=paths,
                           allocation=dict(operations=operations, cycle_anchor="t", basis="trial", **options))
    text = {s.anchor: "task "+s.anchor for r in request.scenarios for s in r.steps}
    return compile_station_input(request, dict(configuration="X", model="part"),
                                 dict(text, t=f"节拍≤{cycle}s", count="7组测试"), draft)["allocation"]


def test_mcp_jobs_keep_source_and_product(tmp_path, monkeypatch):
    call, _, args, *_ = setup(tmp_path, monkeypatch)
    args["request"]["allocation"] = dict(cycle_anchor="1/9/2", reserve_ms=2000, basis="trial",
                                         operations=[cost("1/9/1", 3000), cost("2/9/1", 1001)])
    a = call()["allocation"]
    assert a["minimum_stations"] == 2 and a["pitch_margin_ms"] == 1000
    assert a["handoffs"] == [dict(before="1/9/1", after="2/9/1", upstream=1, downstream=2, scenario="OK")]
    for station in a["stations"]:
        job, = station["jobs"]
        assert job["review"] == plan_station(job["brief"], job["proposal"])
        assert job["review"]["status"] == "hold" and not job["review"]["drawing_tasks"]
        assert job["brief"]["components"][0]["role"] == "reference"
        assert args["request"]["product_sha256"] in job["brief"]["scope_source"]
    args["request"]["allocation"]["cycle_anchor"] = "2/9/1"
    assert not call()["ok"]


def test_alternatives_share_assets_and_allow_bypass():
    routes = [route("OK", "abd"), route("NG", "ac")]
    ops = [cost("a", 3800), cost("b", 3400, "sort"), cost("c", 4600, "sort"), cost("d", 2700)]
    a = split(ops, routes, reserve_ms=800)
    assert [s["anchors"] for s in a["stations"]] == [["a"], ["b", "c"], ["d"]]
    assert a["stations"][1]["peak_ms"] == 4600 and a["stations"][2]["bypass"] == ["NG"]
    assert a["bottlenecks"] == [2] and a["pitch_margin_ms"] == 1000
    assert not a["timing_verified"] and not a["production_release"]


def test_forced_interval_resource_conflicts_and_missing_inputs():
    ops = [cost("a", 2300, "same"), cost("b", 2900), cost("c", 1900, "same")]
    assert split(ops, reserve_ms=0)["issues"] == ["no_partition_with_constraints"]
    r = split(ops, reserve_ms=0, separate=[dict(first="a", second="b", basis="isolate")])
    assert r["conflicts"] == [["a", "b"]] and not r["stations"]
    missing = split(ops[:-1], [route("A", "abc")], reserve_ms=0)
    assert missing["missing"] == ["c"] and not missing["stations"]
    r = split(ops, reserve_ms=0, draft={"page":1,"group_id":"G","routes":[route("X", "acb")]})
    assert r["issues"] == ["unresolved_topology"]


def test_bank_dwell_is_not_handler_time():
    bank = dict(operation_anchor="b", module_name="测试", count_anchor="count", active=7, basis="trial",
                cases=[dict(name="I",basis="trial",unload_ms=1500,load_ms=2100,return_ms=1300,autonomous_ms=38200),
                       dict(name="II",basis="trial",unload_ms=1400,load_ms=2200,return_ms=1100,autonomous_ms=36500)])
    ops = [cost("a", 300), cost("b", 41900), cost("c", 800)]
    r = split(ops, reserve_ms=700, bank=bank)
    assert r["minimum_stations"] == 3 and r["work_margin_ms"] == 700
    assert r["pitch_margin_ms"] == 414 and r["bank"]["matches_declared"]
    assert r["inputs"]["operations"][1]["duration_ms"] == 41900
    assert r["stations"][1]["jobs"][0]["review"]["single_cycle_s"] == 5
    eight = split(ops, reserve_ms=700, bank=dict(bank, active=8))
    job = eight["stations"][1]["jobs"][0]
    baseline = r["stations"][1]["jobs"][0]["brief"]
    assert eight["request_sha256"] in job["brief"]["scope_source"]
    assert plan_station(job["brief"], job["proposal"], baseline)["scope_comparison"]["changes"]
    six = split(ops, reserve_ms=700, bank=dict(bank, active=6))
    assert six["issues"] == ["bank_cycle_exceeded"] and not six["stations"]
    slow = split(ops, reserve_ms=1530, bank=dict(bank, active=8))
    assert "handler_reserve_exceeded" in slow["issues"] and not slow["bank"]["matches_declared"]
    assert slow["overruns"] == [dict(anchor="b", excess_ms=130)]
    with pytest.raises(ValueError, match="every route"):
        split(ops, [route("A","ab"),route("B","ac")], reserve_ms=0, bank=bank)
    with pytest.raises(ValueError, match="duration equal"):
        split([cost("b", 38200)], reserve_ms=0, bank=bank)


def test_boundaries_exhaustive_against_all_assignments():
    # A small fork and a variant bypassing the second operation.
    paths = ["abc", "adc"]
    for durations in itertools.product([1300, 2800, 4100], repeat=4):
        times = dict(zip("abcd", durations))
        r = split([cost(k,t) for k,t in times.items()], [route(p,p) for p in paths], reserve_ms=800)
        feasible = []
        for placement in itertools.product(range(4), repeat=4):
            at = dict(zip("abcd", placement))
            if any([at[k] for k in path] != sorted(at[k] for k in path) for path in paths):
                continue
            peak = max(sum(times[k] for k in path if at[k]==i) for i in set(placement) for path in paths)
            if peak <= 5600:
                feasible.append((len(set(placement)),peak))
        assert (r["minimum_stations"], 5600-r["work_margin_ms"]) == min(feasible)


def test_topology_width_and_rounding():
    ops = [cost(str(i), 1000) for i in range(11)]
    r = split(ops, [route("A", [str(i) for i in range(11)], independent=True)], reserve_ms=1)
    assert r["issues"] == ["search_limit"] and not r["stations"]
    r = split([cost("a", 6401)], reserve_ms=0, cycle="6.400999")
    assert r["overruns"] == [dict(anchor="a", excess_ms=1)]
    with pytest.raises(ValueError, match="duplicate or unrouted"):
        split([cost("a",100),cost("x",101)], [route("A","a")], reserve_ms=0)
    with pytest.raises(ValueError, match="resource"):
        split([cost("a",100,"workpiece")], reserve_ms=0)
