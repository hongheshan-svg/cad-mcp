from fractions import Fraction
from itertools import permutations, product

from pydantic import ValidationError
import pytest

from cadmcp.channel_network import ChannelNetwork, _search, check_network, review_rewire
from cadmcp.row_traverse import RowTraverse, _orders, screen_traverse, select_route
from cadmcp.shared_stage import SharedStage


def _stage(count=4, routing="switchable"):
    return SharedStage(name="tester", basis="trial", routing=routing, channels=count,
                       offset_ms=3900, busy_ms=15800, recovery_ms=1100)


def _network(ports, limit=8, rounds=4):
    return ChannelNetwork(basis="trial", allowed=ports, max_links=limit, max_rounds=rounds)


def _brute(ports, gap, rounds):
    best = None
    for r in range(1, rounds+1):
        for seq in product(*(ports*r)):
            if any(seq[i] == seq[(i+k) % len(seq)] for i in range(len(seq)) for k in range(1, gap)):
                continue
            links = len(set((i % len(ports), c) for i, c in enumerate(seq)))
            if best is None or (links, r) < best:
                best = links, r
    return best


def test_search_matches_enumeration_including_wrap_and_asymmetric_access():
    for ports in product(((1,), (1, 2), (2, 3), (1, 2, 3)), repeat=3):
        for gap in (1, 2, 3, 4):
            cycle, _, complete = _search(ports, gap, 2)
            assert complete
            got = (len(set((i % 3, c) for i, c in enumerate(cycle))), len(cycle)//3) if cycle else None
            assert got == _brute(ports, gap, 2)


@pytest.mark.parametrize("count,links,rounds", [(3, 15, 3), (4, 8, 2), (5, 5, 1)])
def test_minimum_links_and_physical_station_replay(count, links, rounds):
    ports = [list(range(1, count+1))]*5
    order = [1, 3, 5, 4, 2]
    trial = check_network(_network(ports, links), _stage(count), order, 6400, 3900)
    assert trial["search_complete"] and trial["within_limit"]
    assert trial["minimum_links"] == links and trial["rounds"] == rounds
    assert not trial["routing_verified"] and not trial["production_release"]
    assert trial["closest_reuse"]["slack_ms"] >= 0
    for row in trial["by_round"]:
        for i, c in zip(order, row, strict=True):
            assert c in trial["station_channels"][i-1]
    assert check_network(_network(ports, links-1), _stage(count), order, 6400, 3900)["issue"] == "connection_limit"


def test_round_limit_fixed_mode_and_link_loss_are_not_silently_relaxed():
    ports = [[1, 2], [1, 2], [3], [1, 2], [4]]
    order = [1, 2, 3, 4, 5]
    for stage, q in [(_stage(), _network(ports, rounds=1)), (_stage(routing="fixed"), _network(ports)),
                     (_stage(), _network([[1]]+ports[1:]))]:
        r = check_network(q, stage, order, 6400, 3900)
        assert not r["within_limit"] and r["issue"] == "no_periodic_route"
    assert check_network(_network(ports), _stage(), order, 6400, 3900)["within_limit"]
    assert not check_network(_network(ports), _stage(), [1, 3, 5, 4, 2], 6400, 3900)["within_limit"]
    assert _search(((1, 2, 3),)*5, 3, 3, budget=2) == ((), 2, False)


def test_reject_invalid_topology():
    for ports in ([[1, 1], [2]], [[1], []], [[1], [True]], [[1], [0]]):
        with pytest.raises(ValidationError):
            _network(ports)
    with pytest.raises(ValueError, match="cover"):
        check_network(_network([[1], [2]]), _stage(), [1, 1], 6400, 3900)
    with pytest.raises(ValueError, match="outside"):
        check_network(_network([[1], [5]]), _stage(), [1, 2], 6400, 3900)


def test_shortest_rounds_cover_all_permutations_up_to_reversal():
    for n in range(2, 9):
        expected = set()
        for tail in permutations(range(2, n+1)):
            seq = (1, *tail, 1)
            if sum(abs(a-b) for a, b in zip(seq, seq[1:])) == 2*(n-1):
                expected.add(min(seq, seq[::-1]))
        routes = [tuple(order+[1]) for _, order in _orders("min_round_travel", n)]
        assert len(routes) == len(expected) and set(routes) == expected
    with pytest.raises(ValueError, match="eight"):
        list(_orders("min_round_travel", 9))


def test_reorder_respects_fixed_ports_return_and_handler_reserve():
    req = RowTraverse(basis="trial", order="min_round_travel", speed_mm_s=250, acceleration_mm_s2=1000,
                      settle_ms=100, usable_stroke_mm=160, end_allowance_mm=10, handler_reserve_ms=230)
    service = dict(handler_free_ms=5400, load_complete_ms=3900, pitch_limit_ms=6400, process_complete_ms=30800,
                   assumptions=dict(shared_stage=_stage().model_dump()))
    net = _network([[1, 2], [1, 2], [3], [1, 2], [4]])
    report = screen_traverse(req, 35, 5, service, net)
    assert report["channel_search_complete"] and len(report["alternatives"]) == 4
    route = report["alternatives"][report["selected"]]
    assert route["stations"] == [1, 2, 5, 4, 3]
    assert route["handler_slack_ms"] == 230 and route["slack_ms"] == 0
    assert route["channel"]["links"] == 8 and route["channel"]["slack_ms"] == 2300
    assert report["required_stroke_mm"] == 160 and report["max_travel_in_budget_mm"] == 105
    assert route["axis_pitch_bound"] == dict(longest_jump_steps=3, by_time_um=35000, by_stroke_um=35000,
                                              max_pitch_um=35000, exceeds_bound=False, axis_only=True)
    assert report["alternatives"][0]["issues"] == ["handler_reserve"]
    assert not report["timing_verified"] and not report["path_verified"]
    req.handler_reserve_ms = 231
    failed = screen_traverse(req, 35, 5, service, net)
    assert failed["selected"] is None
    bound = failed["alternatives"][-1]["axis_pitch_bound"]
    assert bound["max_pitch_um"] == 34916 and bound["exceeds_bound"]
    req.handler_reserve_ms = 250
    for pitch, ok in [("33.333", True), ("33.333334", False)]:
        timing = screen_traverse(req, Fraction(pitch), 5, service, net)
        assert (timing["selected"] is not None) == ok
        assert timing["alternatives"][-1]["axis_pitch_bound"]["max_pitch_um"] == 33333
    req.handler_reserve_ms = 0
    r = screen_traverse(req, 35, 5, service, net)
    assert r["selected"] != 0
    assert r["alternatives"][r["selected"]]["axis_pitch_bound"]["max_pitch_um"] == 35000
    r["alternatives"][r["selected"]]["issues"].append("axis_rms")
    select_route(r)
    assert r["selected"] == 0
    req.order = "sequential"
    assert len(screen_traverse(req, 35, 5, service, net)["alternatives"]) == 1


def test_minimum_replacements_against_all_small_schedules():
    # Every original pair may be retained even when the schedule never uses it.
    ports = ((1, 2, 3), (1, 2), (1, 3))
    for old in product(((1,), (2,), (1, 2)), ((1,), (1, 2)), ((1,), (3,), (1, 3))):
        installed = {(i, c) for i, row in enumerate(old) for c in row}
        for keep in (((), (), ()), (old[0], (), ()), old):
            protected = {(i, c) for i, row in enumerate(keep) for c in row}
            for gap, limit in product((2, 3), range(3)):
                def cost(seq):
                    used = {(i % 3, c) for i, c in enumerate(seq)}
                    return len(used-installed), len(used), len(seq)//3

                expected = []
                for rounds in (1, 2):
                    for seq in product(*(ports*rounds)):
                        if any(seq[i] == seq[(i+j) % len(seq)] for i in range(len(seq)) for j in range(1, gap)):
                            continue
                        used = {(i % 3, c) for i, c in enumerate(seq)}
                        if len(used | protected) <= len(installed) and cost(seq)[0] <= limit:
                            expected.append(cost(seq))
                cycle, _, complete = _search(ports, gap, 2, installed=old, keep=keep, max_changes=limit)
                assert complete
                assert (cost(cycle) if cycle else None) == min(expected, default=None)


def test_rewire_is_advisory_and_cannot_hide_insufficient_travel_or_search_limit():
    stage = _stage()
    req = RowTraverse(basis="trial", order="min_round_travel", speed_mm_s=250, acceleration_mm_s2=1000,
                      settle_ms=100, usable_stroke_mm=160, end_allowance_mm=10, handler_reserve_ms=250)
    service = dict(handler_free_ms=5400, load_complete_ms=3900, pitch_limit_ms=6400, process_complete_ms=30800,
                   assumptions=dict(shared_stage=stage.model_dump()))
    ports = [[1, 2], [1, 2], [3], [1, 2], [4]]
    study = dict(basis="trial", reachable=[[1, 2, 3, 4]]*5, keep=[[], [], [3], [], []], max_replacements=3,
                 preserve_station_counts=False)
    net = ChannelNetwork(basis="test", allowed=ports, max_rounds=4, max_links=8, rewire=study)
    timing = screen_traverse(req, 35, 5, service, net)
    assert timing["selected"] is None and timing["issues"] and net.allowed == ports
    result = timing["rewire_review"]
    assert result["routes_checked"] == 1 and result["minimum_replacements"] == 3
    assert not result["applied"] and not result["production_release"]
    proposal = result["proposal"]
    assert 3 in proposal["installed"][2] and proposal["slack_ms"] == 120
    assert len(proposal["added"]) == len(proposal["removed"]) == 3
    replay = screen_traverse(req, 35, 5, service, _network(proposal["installed"]))
    assert replay["alternatives"][replay["selected"]]["stations"] == proposal["stations"]
    partial = review_rewire(timing, net, stage, 6400, 3900, budget=1)
    assert partial["status"] == "search_limit" and partial["minimum_replacements"] is None
    assert screen_traverse(req, 33, 5, service, net)["rewire_review"]["status"] == "unchanged"
    assert screen_traverse(req, 43, 5, service, net)["rewire_review"]["status"] == "non_channel_conflict"
    net.rewire.max_replacements = 2
    assert screen_traverse(req, 35, 5, service, net)["rewire_review"]["status"] == "no_candidate"
    net.rewire.max_replacements = 3
    net.rewire.preserve_station_counts = True
    assert screen_traverse(req, 35, 5, service, net)["rewire_review"]["status"] == "no_candidate"
    net.rewire.preserve_station_counts = False
    net.rewire.keep = ports
    assert screen_traverse(req, 35, 5, service, net)["rewire_review"]["proposal"] is None


def test_rewire_preserves_local_port_count_and_unused_locked_pair():
    cfg = RowTraverse(basis="trial", order="sequential", speed_mm_s=250, acceleration_mm_s2=1000,
                      settle_ms=0, usable_stroke_mm=160, end_allowance_mm=0)
    service = dict(handler_free_ms=1300, load_complete_ms=650, pitch_limit_ms=6400, process_complete_ms=16900,
                   assumptions=dict(shared_stage=_stage(3, "fixed").model_dump()))
    study = dict(basis="locked", reachable=[[1, 2, 3], [1, 2], [1]], keep=[[1], [], [1]],
                 max_replacements=2, preserve_station_counts=True)
    net = ChannelNetwork(basis="test", allowed=[[1, 2], [1], [1]], max_links=4, max_rounds=4, rewire=study)
    review = screen_traverse(cfg, 30, 3, service, net)["rewire_review"]
    candidate = review["proposal"]
    assert review["minimum_replacements"] == 2 and candidate["station_count_delta"] == [0, 0, 0]
    assert candidate["installed"] == [[1, 3], [2], [1]]
    assert candidate["channel"]["by_round"] == [[3, 2, 1]]


def test_rewire_requires_complete_unique_stations_and_existing_protected_links():
    original = dict(basis="test", allowed=[[1], [2]], max_rounds=2, max_links=2)
    study = dict(basis="trial", reachable=[[1, 2]]*2, keep=[[], []], max_replacements=1, preserve_station_counts=True)
    for bad in (dict(keep=[[1], [1]]), dict(keep=[[], [], []]), dict(keep=[[1, 1], []]),
                dict(reachable=[[2], [2]]), dict(reachable=[[1, 1], [2]]), dict(max_replacements=True)):
        with pytest.raises(ValidationError):
            ChannelNetwork(**original, rewire={**study, **bad})
    with pytest.raises(ValidationError):
        ChannelNetwork(**{**original, "max_links": 1}, rewire=study)
