"""Fixed-slot access to one shared resource during each nest's autonomous phase."""
from typing import Literal

from pydantic import Field, StrictInt

from .drawing_delivery import Label
from .ir.common import Strict


class SharedStage(Strict):
    basis: Label
    name: Label
    routing: Literal["fixed", "switchable"]
    channels: StrictInt = Field(ge=1, le=128)
    offset_ms: StrictInt = Field(ge=0, le=86_400_000, description="相对计划装件完成时刻的固定启动延时，不得提前")
    busy_ms: StrictInt = Field(gt=0, le=86_400_000, description="已计入每个工况 autonomous_ms 的通道工作窗口")
    recovery_ms: StrictInt = Field(ge=0, le=86_400_000, description="通道释放前独占复位时间，已与产品脱离")


class Changeover(Strict):
    basis: Label
    pieces: StrictInt = Field(ge=1, le=10_000_000)
    common_ms: StrictInt = Field(ge=0, le=86_400_000, description="全线换型公共停机，包括首件验证等串行动作")
    per_nest_ms: StrictInt = Field(ge=0, le=86_400_000, description="单组替换、连接和复核的时间上界")
    crews: StrictInt = Field(ge=1, le=128, description="已具备独立作业条件的并行班组数")


def _ceil(a, b):
    return (a+b-1)//b


def _gap(stage, n):
    if stage.routing == "switchable":
        return stage.channels
    # At least one channel serves ceil(n/c) visits per round. Even the best
    # fixed assignment has a gap <= floor(n/ceil(n/c)) on this circular route.
    return n//_ceil(n, stage.channels)


def channel_floor(stage, n):
    return _ceil(stage.busy_ms+stage.recovery_ms, _gap(stage, n))


def _fixed_order(n, gap):
    # Place q blocks of 'gap' different channels. Distribute the remaining
    # visits at the ends of blocks in columns, one extra channel per column.
    # Each channel then has at least 'gap' visits between starts, including wrap.
    q, remainder = divmod(n, gap)
    return [channel for i in range(q)
            for channel in range(1, gap+1+remainder//q+int(i < remainder % q))]


def _cyclic_check(order, channels, pitch, start, duration):
    """Replay the circular schedule, retaining a witness even across the last visit."""
    previous = {c: i-len(order) for i, c in enumerate(channels)}
    closest = None
    for i, c in enumerate(channels):
        j = previous[c]
        if closest is None or i-j < closest[0]:
            closest = i-j, i, j, c
        previous[c] = i
    gap, i, j, c = closest
    # A predecessor in the preceding round is displayed in the first round.
    begin = start+(j % len(order))*pitch
    return dict(channel=c, from_station=order[j], to_station=order[i], crosses_round=j < 0,
                start_ms=begin, free_ms=begin+duration, next_start_ms=begin+gap*pitch,
                slack_ms=gap*pitch-duration, within_limit=gap*pitch >= duration)


def channel_plan(stage, n, pitch, exchange, stations=None):
    duration = stage.busy_ms+stage.recovery_ms
    needed = _ceil(duration, pitch)
    gap = _gap(stage, n)
    fixed = stage.routing == "fixed"
    channels = _fixed_order(n, gap) if fixed else list(range(1, gap+1))
    minimum = (_ceil(n, n//needed) if n >= needed else None) if fixed else needed
    result = dict(routing=stage.routing, start_ms=exchange+stage.offset_ms, lock_ms=duration,
                  minimum_channels=minimum, required_gap_slots=needed, achieved_gap_slots=gap,
                  pitch_required_ms=channel_floor(stage, n), slack_ms=gap*pitch-duration,
                  max_busy_after_reset_ms=gap*pitch-stage.recovery_ms,
                  within_limit=gap >= needed, routing_verified=False)
    if fixed:
        order = stations if stations is not None else range(1, n+1)
        result["by_visit"] = [dict(station=i, channel=c) for i, c in zip(order, channels, strict=True)]
        check = _cyclic_check(order, channels, pitch, result["start_ms"], duration)
        if check["slack_ms"] != result["slack_ms"] or max(channels) > stage.channels:
            raise ValueError("inconsistent fixed channel schedule")
        result["closest_reuse"] = check
        if list(order) != list(range(1, n+1)):
            # Counterfactual only. An actual installation may be wired differently.
            unchanged = [channels[i-1] for i in order]
            result["keep_sequential_assignment"] = _cyclic_check(
                order, unchanged, pitch, result["start_ms"], duration)
    else:
        # The resource counter must not restart when the physical row wraps.
        result["continuous_channel_cycle"] = channels
    return result


def lot_plan(lot, n, pitch, exchange, stage):
    # Start with empty nests. Keep complete slots for initial loads and
    # drain-only visits. Wait for the last channel to reset before changeover.
    drained = (lot.pieces+n)*pitch
    recovered = ((lot.pieces-1)*pitch+exchange+stage.offset_ms+stage.busy_ms+stage.recovery_ms
                 if stage else 0)
    waves = _ceil(n, lot.crews)
    setup = lot.common_ms+waves*lot.per_nest_ms
    total = max(drained, recovered)+setup
    return dict(pieces=lot.pieces, reserved_slot_ms=pitch, drain_slots=n, row_free_ms=drained,
                last_channel_free_ms=recovered if stage else None, changeover_waves=waves,
                changeover_ms=setup, next_batch_ms=total, mean_ms_per_piece_ceil=_ceil(total, lot.pieces),
                throughput_verified=False)
