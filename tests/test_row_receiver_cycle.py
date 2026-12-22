from copy import deepcopy

import pytest

from cadmcp.receiver_cycle import ReceiverCycle, TransportLoad, screen_cycle, stability

PADS = [(-8, -37), (8, -37), (0, 44)]
CTX = dict(gravity_m_s2=10, pad_error_mm=.3, margin_mm=1.5, count=3, pitch_limit_ms=4200,
           unload_base_ms=1390, unload_ms=1390, handler_ms=3480, occupied_ms=13970)


def profile(**kw):
    args = dict(basis="trial only", friction_min=.3, center_error_mm=.6, factor=1.6, usable_stroke_mm=386,
                end_allowance_mm=12, speed_mm_s=650, acceleration_mm_s2=4000, allow_loaded_derating=True,
                stop_acceleration_mm_s2=90, settle_ms=40, support_ms=140, handover_reset_ms=310, included_unload_ms=0)
    return ReceiverCycle(**{**args, **kw})


def stopped(**kw):
    stop = dict(basis="bounded test", delay_ms=40, forward_acceleration_mm_s2=500, min_deceleration_mm_s2=625)
    return profile(acceleration_mm_s2=500, stop_acceleration_mm_s2=640, stop={**stop, **kw})


def test_stop_inside_deceleration_ramp_not_peak_and_both_ends_count():
    req = stopped()
    support = dict(loaded_acceleration_mm_s2=500, issues=[])
    cycle = screen_cycle(req, CTX, support, -350, None)
    assert cycle["stroke_margin_mm"] == 12
    stop = cycle["stop"]
    assert stop["required_stroke_mm"] == 388.4 and stop["stroke_margin_mm"] == -2.4
    assert "receiver_stop_stroke" in cycle["issues"] and not stop["stop_verified"]
    assert stop["insert"] == stop["withdraw"] == dict(peak_mm_s=pytest.approx(175000**.5),
        critical_speed_mm_s=180, trigger_before_end_mm=32.4, overrun_mm=7.2)
    req.usable_stroke_mm = 388.4
    assert "receiver_stop_stroke" not in screen_cycle(req, CTX, support, 350, None)["issues"]
    req.usable_stroke_mm = 388.399999
    assert "receiver_stop_stroke" in screen_cycle(req, CTX, support, 350, None)["issues"]
    for field in ("forward_acceleration_mm_s2", "min_deceleration_mm_s2"):
        with pytest.raises(ValueError, match="stop bounds"):
            stopped(**{field: 641})
    with pytest.raises(ValueError):
        stopped(min_deceleration_mm_s2=0)


@pytest.mark.parametrize("b,q,t,cap,loaded", [
    (270, 0, 0, 650, 170), (500, 0, 55, 110, 500), (560, 500, 35, 700, 420),
    (625, 500, 40, 160, 210), (625, 0, 0, 650, 500), (540, 75, 17, 600, 330)])
def test_stop_encloses_sampled_trajectory_and_rounds_out_to_micrometers(b, q, t, cap, loaded):
    req = stopped(delay_ms=t, forward_acceleration_mm_s2=q, min_deceleration_mm_s2=b)
    req.speed_mm_s = cap
    result = screen_cycle(req, CTX, dict(loaded_acceleration_mm_s2=loaded, issues=[]), 353, None)
    dt = t/1000
    for key, a in (("insert", 500), ("withdraw", loaded)):
        # Independent position sweep of both ramps and cruise.
        worst = 0
        cruise_end = 353 - min(353/2, cap**2/(2*a))
        for x in [cruise_end, *(353*i/20000 for i in range(20001))]:
            v = min(cap, (2*a*min(x,353-x))**.5)
            worst = max(worst, x + v*dt + q*dt**2/2 + (v+q*dt)**2/(2*b) - 353)
        assert -1e-9 <= result["stop"][key]["overrun_mm"]-worst < .0011


def test_receiver_stability_both_directions_slip_braking_and_center_error():
    center = (0, -33.8, 29)
    support = stability(profile(), CTX, PADS, center, 0)
    assert support["tip_limit_mm_s2"] == pytest.approx(.8*10000/29.6/1.6)
    assert support["loaded_acceleration_mm_s2"] == 168 and not support["issues"]
    assert min(v["loaded_margin_mm"] for v in support["edges"]) > 0
    assert min(v["stop_margin_mm"] for v in support["edges"]) > 0
    inverted = stability(profile(), CTX, [(x, -y) for x, y in reversed(PADS)], (0, 33.8, 29), 0)
    assert inverted["tip_limit_mm_s2"] == pytest.approx(support["tip_limit_mm_s2"])
    assert stability(profile(stop_acceleration_mm_s2=169), CTX, PADS, center, 0)["issues"] == ["stop_overturn"]
    fast = stability(profile(allow_loaded_derating=False), CTX, PADS, center, 0)
    assert fast["issues"] == ["overturn", "slide"]
    slip = stability(profile(friction_min=.005), CTX, PADS, center, 0)
    assert slip["loaded_acceleration_mm_s2"] == 31 and slip["issues"] == ["stop_slide"]
    short = stability(profile(), CTX, PADS, (2.5, -.5, 5), 0)
    assert "static_margin" in short["issues"]
    assert "withdraw_ms" not in screen_cycle(profile(), CTX, short, 353, None)
    with pytest.raises(ValueError, match="degenerate"):
        stability(profile(), CTX, [(2, 2), (4, 4), (7, 7)], center, 0)


def test_receiver_timing_replaces_only_explicit_credit_preserves_floor_and_counts_wrap():
    load = dict(issues=[], loaded_acceleration_mm_s2=140)
    r = screen_cycle(profile(), CTX, load, -355, 520)
    assert (r["insert_ms"], r["withdraw_ms"], r["horizontal_ms"]) == (709, 3185, 3974)
    assert r["extra_ms"] == 4424 and r["pitch_required_ms"] == 7904
    assert r["issues"] == ["receiver_horizontal_budget", "receiver_handler", "receiver_nest"]
    assert not screen_cycle(profile(), dict(CTX, pitch_limit_ms=7904), load, 355, 3974)["issues"]
    reserved = screen_cycle(profile(), dict(CTX, pitch_limit_ms=7904, handler_reserve_ms=1), load, 355, 3974)
    assert reserved["issues"] == ["handler_reserve"] and reserved["pitch_required_ms"] == 7905
    assert "receiver_stroke" in screen_cycle(profile(), CTX, load, 363, None)["issues"]
    assert screen_cycle(profile(), CTX, load, 362, None)["stroke_margin_mm"] == 0
    floor = screen_cycle(profile(included_unload_ms=520), dict(CTX, unload_ms=1475), load, 355, None)
    assert floor["extra_ms"] == 4424-520-85
    nest = screen_cycle(profile(), dict(CTX, handler_ms=2100, occupied_ms=19850), load, 355, None)
    assert nest["pitch_required_ms"] == 8092


def test_exit_reconstructs_only_the_carried_group():
    from cadmcp.handoff_pick import release_frames, same_pick_route
    from cadmcp.ir.assembly_resolve import translate

    frames = {k: translate(0, v, 10) for k, v in (("Load1_0", -277), ("Receiver", -276), ("Rest_1", 0))}
    result = dict(status="screened", selected=0, stability=dict(loaded_acceleration_mm_s2=140), candidates=[
        dict(park_offset_y_mm=-276, cycle=dict(withdraw_ms=3185),
             stages=dict(withdraw=dict(travels_mm={"Load1_0": -276, "Receiver": -276})))])
    replay = release_frames(dict(pick_sweep=result), frames)
    assert [v[1][3] for v in replay.values()] == [-1, 0, 0]
    assert frames["Receiver"][1][3] == -276
    altered = deepcopy(result)
    altered["stability"]["loaded_acceleration_mm_s2"] -= 1
    assert not same_pick_route(result, altered)
    altered = deepcopy(result)
    altered["candidates"][0]["cycle"]["withdraw_ms"] += 1
    assert not same_pick_route(result, altered)


def test_transport_target_no_derating_or_mixed_contacts():
    from cadmcp.row_rest import RowRest

    load = TransportLoad(**profile().model_dump(include=set(TransportLoad.model_fields)))
    assert "overturn" in stability(load, CTX, PADS, (0, -33.8, 29), 0)["issues"]
    with pytest.raises(ValueError, match="plain pads"):
        RowRest(basis="trial", material="AL6061", part_no="REST", pad_diameter_mm=4, pad_height_mm=2.5,
                base_thickness_mm=7, inset_mm=2.5, passage_mm=9.5, clearance_loss_mm=.15, min_land_mm=1.2,
                pad_error_mm=.3, minimum_depth_mm=1, minimum_margin_mm=1.5, pitch_xy_mm=[2, 2],
                transport=load, shared_contact="common")
