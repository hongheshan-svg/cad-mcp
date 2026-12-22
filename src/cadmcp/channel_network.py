"""Plan periodic channel use with restricted physical connections on a station row."""
from functools import lru_cache
from typing import Annotated

from pydantic import Field, StrictBool, StrictInt, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .shared_stage import _ceil, _cyclic_check

Channel = Annotated[StrictInt, Field(ge=1, le=128)]
Ports = Annotated[list[Channel], Field(min_length=1, max_length=16)]


class RewireStudy(Strict):
    basis: Label
    preserve_station_counts: StrictBool = Field(description="是否同时固定每个工位的连接数。总连接数始终固定")
    reachable: list[Ports] = Field(min_length=2, max_length=24, description="含原连接的全部可达通道，按物理工位列出")
    keep: list[Annotated[list[Channel], Field(max_length=16)]] = Field(
        min_length=2, max_length=24, description="每站必须保留的原连接，空列表表示该站没有锁定连接")
    max_replacements: StrictInt = Field(ge=0, le=384, description="总连接数不变时最多替换多少对，仅供试算")


class ChannelNetwork(Strict):
    basis: Label
    allowed: list[Ports] = Field(min_length=2, max_length=24, description="按物理工位 1 至 N 登记可接通的通道编号")
    max_rounds: StrictInt = Field(ge=1, le=8, description="允许周期表重复前的最大完整轮数")
    max_links: StrictInt = Field(ge=1, le=384, description="允许使用的工位与通道配对数上限，不代表阀件数量")
    rewire: RewireStudy | None = None

    @model_validator(mode="after")
    def distinct(self):
        if any(len(set(row)) != len(row) for row in self.allowed):
            raise ValueError("duplicate channel at one station")
        if study := self.rewire:
            if sum(map(len, self.allowed)) > self.max_links:
                raise ValueError("rewire requires installed links within max_links")
            for current, reachable, keep in zip(self.allowed, study.reachable, study.keep, strict=True):
                if (len(set(reachable)) != len(reachable) or len(set(keep)) != len(keep)
                        or not set(keep) <= set(current) <= set(reachable)):
                    raise ValueError("require unique channels and keep <= installed <= reachable at each station")
        return self


@lru_cache(maxsize=96)
def _search(ports, gap, rounds, budget=120_000, *, installed=(), keep=(), max_changes=0, preserve_counts=False):
    """Minimize new links, then used links and rounds for a fixed order."""
    n = len(ports)
    channels = set().union(*ports)
    # Renaming two unused channels is safe only when it also preserves
    # replacement cost and any mandatory installed connections.
    masks = {c: tuple(tuple(i for i, row in enumerate(matrix) if c in row)
                      for matrix in (ports, installed, keep)) for c in channels}
    capacity = sum(map(len, installed or ports))
    best, score = (), (max_changes+1, capacity+1)
    nodes = 0
    schedule = []
    first, last = {}, {}
    used = [set() for _ in ports]
    counts = list(map(len, keep)) if keep else [0]*n

    def visit(index, links, changes, occupied):
        nonlocal best, score, nodes
        # Each unvisited station needs one more connection. Equal-cost longer
        # cycles cannot improve the earlier incumbent.
        if (nodes >= budget or changes > max_changes or occupied > capacity
                or (changes, links+max(0, n-index)) >= score):
            return
        nodes += 1
        if index == size:
            best, score = tuple(schedule), (changes, links)
            return
        station = index % n
        seen = set()

        def priority(c):
            return (bool(installed) and c not in installed[station], c not in used[station])

        for c in sorted(ports[station], key=priority):
            added = c not in used[station]
            extra = added and (not keep or c not in keep[station])
            if preserve_counts and extra and counts[station] >= len(installed[station]):
                continue
            previous = last.get(c)
            if previous is None:
                # Unused channels with the same reachable stations are interchangeable.
                if masks[c] in seen:
                    continue
                seen.add(masks[c])
                first[c] = index
            elif index-previous < gap or size+first[c]-index < gap:
                continue
            used[station].add(c)
            last[c] = index
            schedule.append(c)
            # Protected links consume capacity even if absent from this cycle.
            new = added and bool(installed) and c not in installed[station]
            counts[station] += extra
            visit(index+1, links+added, changes+new, occupied+extra)
            counts[station] -= extra
            schedule.pop()
            if added:
                used[station].remove(c)
            if previous is None:
                del last[c], first[c]
            else:
                last[c] = previous
            if nodes >= budget or score == (0, n):
                return

    if len(masks) >= gap:
        for period in range(1, rounds+1):
            size = period*n
            if size >= gap:
                visit(0, 0, 0, sum(map(len, keep)))
            if score == (0, n) or nodes >= budget:
                break
    return best, nodes, nodes < budget or score == (0, n)


def check_network(network, stage, order, pitch, exchange):
    n = len(order)
    if len(network.allowed) != n or sorted(order) != list(range(1, n+1)):
        raise ValueError("channel network must cover each station exactly once")
    if any(max(row) > stage.channels for row in network.allowed):
        raise ValueError("channel outside the shared stage")
    duration = stage.busy_ms+stage.recovery_ms
    gap = _ceil(duration, pitch)
    periods = 1 if stage.routing == "fixed" else network.max_rounds
    ports = tuple(tuple(sorted(network.allowed[i-1])) for i in order)
    cycle, nodes, complete = _search(ports, gap, periods)
    out = dict(search_complete=complete, nodes=nodes, rounds_limit=periods,
               required_gap_slots=gap, within_limit=False, routing_verified=False, production_release=False)
    if not cycle:
        return dict(out, issue="no_periodic_route" if complete else "search_limit")
    result = _replay(network.allowed, order, cycle, pitch, exchange, stage)
    links = result["links"]
    out.update(result, minimum_links=links if complete else None)
    if links > network.max_links:
        return dict(out, issue="connection_limit" if complete else "search_limit")
    return dict(out, within_limit=True)


def _replay(allowed, order, cycle, pitch, exchange, stage):
    n = len(order)
    duration = stage.busy_ms+stage.recovery_ms
    rounds = len(cycle)//n
    visits = order*rounds
    physical = [set() for _ in order]
    for station, c in zip(visits, cycle, strict=True):
        if c not in allowed[station-1]:
            raise ValueError("unreachable channel in proposed schedule")
        physical[station-1].add(c)
    links = sum(map(len, physical))
    check = _cyclic_check(visits, cycle, pitch, exchange+stage.offset_ms, duration)
    if not check["within_limit"]:
        raise ValueError("cyclic channel replay failed")
    achieved = (check["slack_ms"]+duration)//pitch
    return dict(rounds=rounds, links=links, station_channels=[sorted(v) for v in physical],
                by_round=[list(cycle[i:i+n]) for i in range(0, len(cycle), n)],
                closest_reuse=check, slack_ms=check["slack_ms"], achieved_gap_slots=achieved,
                pitch_required_ms=_ceil(duration, achieved))


def _pairs(matrix):
    return {(station, c) for station, row in enumerate(matrix, 1) for c in row}


def review_rewire(timing, network, stage, pitch, exchange, *, budget=480_000):
    """Advisory only. Never change a route's checks, its selection, or build eligibility."""
    study = network.rewire
    if any(max(row) > stage.channels for row in study.reachable):
        raise ValueError("reachable channel outside the shared stage")
    out = dict(applied=False, routing_verified=False, production_release=False, search_complete=True,
               minimum_replacements=None, proposal=None, routes_checked=0, nodes=0)
    if timing["selected"] is not None:
        return dict(out, status="unchanged", minimum_replacements=0)
    # Changing wires cannot resolve a stroke, load, or cycle violation.
    routes = [r for r in timing["alternatives"] if set(r["issues"]) <=
              {"connection_limit", "no_periodic_route", "search_limit"}]
    if not routes:
        return dict(out, status="non_channel_conflict")
    before, protected = _pairs(network.allowed), _pairs(study.keep)
    gap = _ceil(stage.busy_ms+stage.recovery_ms, pitch)
    periods = 1 if stage.routing == "fixed" else network.max_rounds
    share = min(120_000, budget//len(routes))
    best = None
    for route in routes:
        order = route["stations"]

        def visit_rows(rows):
            return tuple(tuple(sorted(rows[i-1])) for i in order)

        cycle, nodes, complete = _search(visit_rows(study.reachable), gap, periods, budget=share,
                                         installed=visit_rows(network.allowed), keep=visit_rows(study.keep),
                                         max_changes=study.max_replacements, preserve_counts=study.preserve_station_counts)
        out["nodes"] += nodes
        out["routes_checked"] += 1
        out["search_complete"] &= complete
        if not cycle:
            continue
        used = set(zip(order*(len(cycle)//len(order)), cycle, strict=True))
        added = sorted(used-before)
        # Retain all other old connections. Any unused, unprotected pair
        # can supply a replacement slot under the fixed-count model.
        removable = sorted(before-protected-used)
        if study.preserve_station_counts:
            removed = []
            for station in order:
                needed = sum(i == station for i, _ in added)
                removed.extend([pair for pair in removable if pair[0] == station][:needed])
        else:
            removed = removable[:len(added)]
        after = before.difference(removed).union(added)
        if len(after) != len(before) or not protected <= after <= _pairs(study.reachable):
            raise ValueError("invalid fixed-count rewire proposal")
        installed = [sorted(c for s, c in after if s == i) for i in range(1, len(order)+1)]
        delta = [len(a)-len(b) for a, b in zip(installed, network.allowed, strict=True)]
        if study.preserve_station_counts and any(delta):
            raise ValueError("station connection count changed")
        check = _replay(installed, order, cycle, pitch, exchange, stage)
        required = max(route["pitch_required_ms"], check["pitch_required_ms"])
        rank = (len(added), required, check["links"], check["rounds"])
        if best is None or rank < best:
            best = rank
            out["proposal"] = dict(stations=order, removed=removed, added=added, installed=installed,
                                   station_count_delta=delta,
                                   replacements=len(added), channel=check, pitch_required_ms=required,
                                   slack_ms=pitch-required, handler_slack_ms=route["handler_slack_ms"])
    if not out["search_complete"]:
        return dict(out, status="search_limit")
    if best is None:
        return dict(out, status="no_candidate")
    return dict(out, status="review", minimum_replacements=best[0])
