from types import SimpleNamespace as NS

import pytest

from cadmcp.adapters.solidworks import body_clearance as bc


def occurrence(name, count, mass):
    def properties(_):
        if isinstance(mass, Exception):
            raise mass
        return mass

    return NS(Name2=name, ReferencedConfiguration="active", IsHidden=lambda _: False,
              IsSuppressed=lambda: False, solids=[NS(Name=str(i), GetMassProperties=properties)
                                                 for i in range(count)])


@pytest.fixture
def ex(monkeypatch):
    monkeypatch.setattr(bc, "component_solids", lambda ex, comp: comp.solids)
    monkeypatch.setattr(bc, "placed_solid", lambda ex, comp, body: body)
    monkeypatch.setattr(bc, "_exact_box", lambda ex, body: [0., 0., 0., .001, .002, .003])
    return NS(pythoncom=NS(), sw=NS(GetModeler=lambda: object()), _qi=lambda raw, _: raw)


@pytest.mark.parametrize("bad", [None, (1,), OSError("mass unavailable"), [0]*4, [0, 0, 0, float("nan")]])
def test_measure_unavailable_and_internal_iterator(monkeypatch, ex, bad):
    parts = {"A": occurrence("A", 6, [0, 0, 0, .001]), "B": occurrence("B", 1, bad)}

    def check(ex, modeler, left, right, coincident):
        if right is parts["B"].solids[0]:
            raise ValueError("incomplete")
        return {"regions": [{"volume_mm3": .25}, {"volume_mm3": .5}]}

    monkeypatch.setattr(bc, "_kernel_result", check)
    r = bc.measure_solids(ex, parts, internal=iter(["A"]))
    assert r["status"] == "hold" and not r["production_release"]
    assert r["unmeasured_volumes"] == [6] and r["solids"][6]["volume_error"]
    assert r["solids"][6]["bounds_mm"] == [0, 1, 0, 2, 0, 3]
    assert r["total"] == len({(p["left"], p["right"]) for p in r["pairs"]}) == 21
    assert sum(p["status"] == "unmeasured" for p in r["pairs"]) == 6
    assert sum(p.get("volume_mm3", 0) == .75 for p in r["pairs"]) == 15
    assert bc.measure_solids(ex, parts)["total"] == 6


def test_reject_wrong_instance(ex):
    a = occurrence("A", 1, None)
    with pytest.raises(ValueError):
        bc.measure_solids(ex, {"B": a})
    with pytest.raises(ValueError):
        bc.measure_solids(ex, {"A": a}, internal=["C"])
