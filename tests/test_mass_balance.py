import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from cadmcp.adapters.solidworks.compile import compile_part
from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.materials import mass_balance


def sample():
    return PartSpec(name="Bush", material="SUS304", part_no="T-001", title="试验轴套",
                    base=dict(type="shaft", steps=[dict(length=24, diameter=20)], bores=[dict(diameter=10)],
                              opposed_flats=dict(across=16, offset=7.25, length=7.5)))


def measurement(model, *, density=8000, volume=None, name="AISI 304", override=False):
    solid = (volume if volume is not None else model.volume_mm3) * 1e-9
    mp = SimpleNamespace(Mass=density*solid, Volume=solid, OverrideMass=override)
    ex = object.__new__(SwExecutor)
    ex.readback = {}
    ex.material_map = {"SUS304": ("shop", "AISI 304")}
    ex.model = SimpleNamespace(Extension=SimpleNamespace(CreateMassProperty=lambda: mp),
                               GetPartBox=lambda _: None,
                               GetMaterialPropertyName2=lambda *_: (name, r"C:\private\shop.sldmat"))
    args, = [op.args for op in compile_part(sample(), model) if op.op == "measure_mass"]
    ex.op_measure_mass(**args)
    return dict(ex.readback, source="cad")


def test_native_density_and_volume_may_cancel_even_with_exact_mass():
    p = resolve_part(sample())
    r = measurement(p, volume=p.volume_mm3*7930/8000)
    check = mass_balance(p, r)
    assert check["database"] == "shop.sldmat"
    assert check["status"] == "review" and check["net_difference_kg"] == pytest.approx(0)
    assert check["density_effect_kg"] > 0 and check["volume_effect_kg"] == pytest.approx(-check["density_effect_kg"])
    same = mass_balance(p, measurement(p, density=7930, volume=p.volume_mm3*.9))
    assert same["status"] == "density_match" and same["volume_effect_kg"] < 0
    with pytest.raises(OpFailed, match="material mapping"):
        measurement(p, name="SUS304")
    with pytest.raises(OpFailed, match="mass or solid volume"):
        measurement(p, volume=0)


def test_override_and_bad_telemetry_cannot_certify_density():
    p = resolve_part(sample())
    values = measurement(p, density=7930)
    for change in (dict(override_mass=True), dict(override_mass=None), dict(volume_mm3=True),
                   dict(density_kg_m3=8000), dict(mass_kg=float("nan")), dict(mapped_grade="304")):
        assert mass_balance(p, dict(values, **change))["status"] == "unverified"
    assert mass_balance(p, dict(values, source="estimate")) is None


def test_small_drift_reaches_build_validation_and_review(svc, monkeypatch):
    svc.change_begin("Drift")
    adapter = svc._target().adapter
    original = adapter.build_part

    def build(spec, resolved, folder):
        br = original(spec, resolved, folder)
        br.measured.update(measurement(resolved))
        return br

    monkeypatch.setattr(adapter, "build_part", build)
    result = svc.build(sample())
    assert result["mass_balance"]["grade"] == "SUS304"
    assert result["mass_balance"]["native_material"] == "AISI 304"
    assert result["mass_balance"]["density_effect_kg"] == pytest.approx(.0003786730579)
    rules = {issue["rule"] for issue in result["rules"]["findings"]}
    assert "M002" in rules and "M001" not in rules and "R018" not in rules
    assert any(item["rule"] == "M002" for item in svc.validate()["models"][0]["findings"])
    review = svc.prepare_review()
    evidence = json.loads(Path(review["evidence"]).read_text("utf8"))
    assert evidence["models"][0]["mass_balance"] == result["mass_balance"]
    safety, cost = review["design_review"][:2]
    assert "M002" in str(safety) and "43.277 g" in str(cost) and "42.898 g" in str(cost)
