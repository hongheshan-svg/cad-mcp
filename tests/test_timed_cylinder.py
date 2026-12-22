from copy import deepcopy

import pytest

from test_station_allocation import cost, route, split


def model(name="A", **changes):
    review = dict(source="fixture", verdict="acceptable")
    raw = dict(model=name, geometry_source="fixture", limits_source="fixture", retention_source="fixture",
               usable_stroke_mm=40., push_area_mm2=200., pull_area_mm2=150., push_loss_N=0., pull_loss_N=0.,
               internal_moving_kg=0., peak_limit_mm_s=400., kinetic_limit_J=.08,
               safety_review=review, manufacturing_review=review, installation_review=review,
               cost_source="fixture", cost_cny=20.)
    return dict(raw, **changes)


def visit(key="b", phase="unload", other=1290):
    load = dict(mass_kg=1., resistance_N=0.)
    return dict(anchor=key, phase=phase, other_ms=other, extend=load, retract=load)


def axis(occurrence="X", **changes):
    return dict(dict(occurrence=occurrence, extension="horizontal", evidence="documented",
                     travel_mm=36., reserve_mm=4., basis="fixture", ramp_permille=250,
                     supply_min_MPa=.4, exhaust_max_MPa=0., force_factor=1.,
                     visits=[visit()], candidates=[model()]), **changes)


def run(*axes, reserve=700, count=7, extra=None):
    bank = dict(operation_anchor="b", module_name="测试", count_anchor="count", active=count, basis="trial",
                cases=[dict(name="I", basis="trial", unload_ms=1500, load_ms=2100,
                            return_ms=1300, autonomous_ms=38200)])
    if extra:
        bank["cases"].append(dict(bank["cases"][0], name="II", **extra))
    op = cost("b", 41800)
    op["resources"] = sorted({a["occurrence"] for a in axes})
    return split([op], reserve_ms=reserve, actuators=list(axes), bank=bank)


def test_phase_limits_and_retiming_replay():
    a = run(axis())
    candidate, = a["actuators"]["X"]["candidates"]
    v, = candidate["visits"]
    assert v["extend"]["minimum_ms"] == 120 and v["extend"]["peak_mm_s"] == 400.
    assert v["extend"]["controlling"] == ["speed", "kinetic"]
    assert v["retract"]["acceleration_m_s2"] == pytest.approx(40/3)
    assert v["margin_ms"] == -30 and candidate["issues"] == ["phase_overrun"]
    trial, = a["bank_retiming"]["trials"]
    assert trial["operation_ms"] == 41830 and trial["nest_margin_ms"] == 2970
    assert trial["partition_pitch_ms"] == 5976 and trial["handler_margin_ms"] == 770
    assert a["bank"]["phase_bounds_ms"]["unload_ms"] == 1500 and trial["timing_changed"]
    assert a["stations"][0]["jobs"][0]["actuator_keys"] == ["X"]


def test_combinations_do_not_take_the_same_time_twice():
    x = axis(candidates=[model(), model("short", usable_stroke_mm=39.)])
    y = axis("Y", visits=[visit(phase="load", other=1880)])
    a = run(x, y, reserve=1460)
    trial, = a["bank_retiming"]["trials"]
    assert trial["models"] == {"X":"A", "Y":"A"} and trial["operation_ms"] == 41850
    assert trial["pitch_margin_ms"] == -10 and trial["handler_margin_ms"] == -10
    assert a["bank_retiming"]["excluded"][0]["model"] == "short"
    assert not a["bank_retiming"]["motion_authorized"]
    with pytest.raises(ValueError, match="one timed"):
        run(x, axis("Y"))


def test_gravity_and_braking_matter_on_both_legs():
    low = model(pull_area_mm2=20.)
    y = axis(extension="down", candidates=[low, model("B", retention_source=None)])
    r = run(y)["actuators"]["X"]
    for leg in ("extend","retract"):
        assert r["candidates"][0]["visits"][0][leg]["insufficient_force"] == ["pull"]
    assert "retention_unverified" in r["candidates"][1]["issues"]
    assert not r["comparison"]["preferred"]
    v = r["candidates"][1]["visits"][0]
    assert v["extend"]["required_N"]["pull"] == pytest.approx(40/3+9.80665)
    y["extension"] = "up"
    assert run(y)["actuators"]["X"]["candidates"][0]["visits"][0]["extend"]["limits_ms"]["pull"] == 155


def test_keep_all_cases_and_bound_the_fastest_phase():
    a = run(axis(visits=[visit(other=1210)]), extra=dict(unload_ms=1380))
    row, = a["actuators"]["X"]["candidates"]
    assert row["visits"][0]["margin_ms"] == -70
    trial, = a["bank_retiming"]["trials"]
    assert [c["unload_ms"] for c in trial["cases"]] == [1500,1450]
    assert trial["handler_margin_ms"] == 800


def test_unevidenced_claims_and_priority_order():
    options = [model("cheap"), model("safe", cost_cny=50., safety_review=dict(source="test",verdict="preferred"))]
    motion = axis(visits=[visit(other=1260)], candidates=options)
    assert run(motion)["actuators"]["X"]["comparison"]["preferred"] == ["safe"]
    assert not run(dict(motion,evidence="trial"))["actuators"]["X"]["comparison"]["preferred"]
    no_price = deepcopy(motion)
    no_price["candidates"][1].pop("cost_source")
    assert not run(no_price)["actuators"]["X"]["comparison"]["preferred"]
    no_loss = run(axis(candidates=[model(pull_loss_N=None)]))
    assert no_loss["bank_retiming"]["reason"] == "no_calculable_combination"
    assert no_loss["actuators"]["X"]["candidates"][0]["missing"] == ["pull_loss_N"]


def test_bind_every_action_and_route_to_one_cylinder():
    paths = [route("OK","ab"), route("NG","ac")]
    ops = [cost("a",200),cost("b",1500,"X"),cost("c",1390,"X")]
    visits = [visit(k,"operation") for k in "bc"]
    r = split(ops, paths, reserve_ms=150, actuators=[axis(visits=visits)])
    row, = r["actuators"]["X"]["candidates"]
    assert [v["margin_ms"] for v in row["visits"]] == [-30,-140]
    with pytest.raises(ValueError, match="exactly"):
        split(ops, paths, reserve_ms=150, actuators=[axis(visits=visits[:1])])
    with pytest.raises(ValueError, match="bind bank"):
        run(axis(visits=visits[:1]))
    with pytest.raises(ValueError, match="duplicate timed"):
        run(axis(candidates=[model(),model("a")]))
    with pytest.raises(ValueError, match="duplicate actuator"):
        run(axis(),axis())


def test_search_bound_and_triangle():
    axes = [axis(phase, ramp_permille=500, visits=[visit(phase=phase,other=0)],
                 candidates=[model(str(i)) for i in range(6)]) for phase in ("load","unload","return")]
    a = run(*axes)
    assert a["actuators"]["load"]["candidates"][0]["visits"][0]["extend"]["minimum_ms"] == 180
    assert a["bank_retiming"]["reason"] == "search_limit" and not a["bank_retiming"]["trials"]
