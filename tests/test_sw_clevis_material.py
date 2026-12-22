"""The final cold measurement must use the same material route as creation."""
from contextlib import nullcontext
from types import SimpleNamespace as NS

import pytest

from cadmcp.adapters.solidworks.adapter import _digest, _saved_part_measurements
from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
from cadmcp.ir import PartSpec


def _observe(tmp_path, *, label="Q235A", density=7850., explicit=True):
    spec = PartSpec(name="Bracket", part_no="TEST-BRACKET", title="Trial", material="Q235A" if explicit else "Q235",
                    material_density_kg_m3=7850. if explicit else None,
                    base=dict(type="extrude", profile=dict(shape="rect", width=20., height=30.), thickness=4.))
    path = tmp_path / "Bracket.SLDPRT"
    path.write_bytes(b"fixture")
    props = NS(Volume=2.4e-6, Mass=2.4e-6*density)
    body = NS(GetExtremePoint=lambda x, y, z, *_: (True, .01*x, .015*y, .004*max(z, 0)))
    doc = NS(IsOpenedReadOnly=lambda: True, GetSaveFlag=lambda: False, GetPathName=lambda: str(path),
             GetCustomInfoValue=lambda *_: spec.part_no, Extension=NS(CreateMassProperty=lambda: props),
             GetMaterialPropertyName2=lambda *_: (label, "fixture.sldmat"), GetPartBox=lambda _: None,
             GetBodies2=lambda *_: [body])
    saved = NS(model=doc, readback={}, material_map={spec.material: ("Site", "Alias")}, pythoncom=NS(),
               _qi=lambda obj, _: obj, _k=lambda _, value: value)
    saved.op_measure_mass = SwExecutor.op_measure_mass.__get__(saved)
    adapter = NS(_saved_part_guard=lambda: None, _project_pid=17, sw=NS(GetOpenDocumentByName=lambda _: None),
                 _native_document=lambda *a, **kw: nullcontext(saved))
    return _saved_part_measurements(adapter, path, spec, _digest(path))


def test_cold_explicit_material_bypasses_local_alias(tmp_path):
    proof = _observe(tmp_path)
    assert proof["material"] == "Q235A" and "mapped_grade" not in proof
    assert proof["density_kg_m3"] == pytest.approx(7850.)


def test_ordinary_library_grade_keeps_its_mapping(tmp_path):
    proof = _observe(tmp_path, label="Alias", explicit=False)
    assert proof["material"] == "Alias" and proof["mapped_grade"] == "Q235"


@pytest.mark.parametrize("label,density", [("Alias", 7850.), ("Q235A", 7849.)])
def test_alias_or_density_drift_fails_last_measurement(tmp_path, label, density):
    with pytest.raises(OpFailed, match="expected Q235A"):
        _observe(tmp_path, label=label, density=density)
